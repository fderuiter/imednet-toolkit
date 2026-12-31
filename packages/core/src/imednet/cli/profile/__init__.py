"""CLI commands for managing named TOML configuration profiles."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Literal

from imednet._profile_resolution import (
    canonical_auth_mode_cli_value,
    filter_credentials_for_auth_mode,
    normalize_auth_mode,
)
from imednet.auth.credentials import Credentials
from imednet.auth.stores import (
    VAULT_KEY_ENV,
    VAULT_PASSPHRASE_ENV,
    CredentialStoreStatus,
    EncryptedFileCredentialStore,
    _describe_store_backend,
    _select_credentials_auth_mode,
    inspect_credential_store,
    resolve_credential_store,
)
from imednet.config import ResultResolutionPolicy, parse_result_resolution_policy
from imednet.constants import DEFAULT_BASE_URL
from imednet.errors.validation import ConfigurationError
from imednet.profiles import (
    EnvironmentTier,
    ProfileConfig,
    _validate_profile_name,
    clear_active_profile,
    load_config_registry,
    normalize_environment_tier,
    remove_profile,
    set_active_profile,
    upsert_profile,
)
from imednet.utils.validators import parse_bool

from ..auth import (
    _VAULT_KEY_SPEC,
    _VAULT_PASSPHRASE_SPEC,
    _VAULT_UNLOCK_FLAG_SPECS,
    _add_credential_store_args,
    _clear_credential_store_entry,
    _resolve_cli_secret,
    _SecretInputSpec,
    _unlock_vault_store_for_write,
    _validate_secret_stdin_args,
)
from ..decorators import (
    cli_secret_context,
    redact_cli_secrets,
    register_cli_secret_env_vars,
    validate_cli_path_segment,
)
from ..utils._prod_guard import (
    ProdConfirmationRequest,
    add_confirm_prod_arg,
    require_prod_confirmation,
    sanitize_endpoint_display,
)
from ..utils.args import add_output_format, resolve_output_format
from ..utils.output import display_list, print_error
from ..utils.profiles import infer_environment_tier
from ..utils.terminal import SIMULATION_MODE_ENV

_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_PROFILE_API_KEY_SPEC = _SecretInputSpec(
    flag_attr="api_key",
    flag_name="--api-key",
    stdin_attr="api_key_stdin",
    stdin_flag="--api-key-stdin",
    label="API key",
)
_PROFILE_SECURITY_KEY_SPEC = _SecretInputSpec(
    flag_attr="security_key",
    flag_name="--security-key",
    stdin_attr="security_key_stdin",
    stdin_flag="--security-key-stdin",
    label="security key",
)
_PROFILE_OIDC_TOKEN_SPEC = _SecretInputSpec(
    flag_attr="oidc_token",
    flag_name="--oidc-token",
    stdin_attr="oidc_token_stdin",
    stdin_flag="--oidc-token-stdin",
    label="OIDC token",
)
_PROFILE_ADD_SECRET_FLAG_SPECS: tuple[_SecretInputSpec, ...] = (
    _PROFILE_API_KEY_SPEC,
    _PROFILE_SECURITY_KEY_SPEC,
    _PROFILE_OIDC_TOKEN_SPEC,
    *_VAULT_UNLOCK_FLAG_SPECS,
)


def _resolve_profile_environment(
    profile: ProfileConfig,
) -> tuple[EnvironmentTier, Literal["explicit", "inferred"]]:
    """Return ``(effective_tier, source)`` for a stored profile."""
    effective_tier = infer_environment_tier(
        profile.base_url,
        simulation=bool(profile.simulation_mode),
        explicit=profile.environment,
    )
    is_explicit = profile.environment is not None and (
        not bool(profile.simulation_mode) or effective_tier == profile.environment
    )
    source: Literal["explicit", "inferred"] = "explicit" if is_explicit else "inferred"
    return effective_tier, source


def _format_environment_display(
    tier: EnvironmentTier,
    source: Literal["explicit", "inferred"],
) -> str:
    """Format an environment tier for human-readable table/CSV output."""
    return tier if source == "explicit" else f"{tier} (inferred)"


def _resolve_profile_credential_status(
    profile: ProfileConfig,
) -> tuple[CredentialStoreStatus, str, str | None]:
    """Inspect non-secret credential store metadata and effective source/auth mode for *profile*."""
    store_status = inspect_credential_store(
        profile=profile.name,
        auth_mode=profile.auth_mode,
        raise_on_config_error=False,
    )
    try:
        normalized_mode = normalize_auth_mode(profile.auth_mode) if profile.auth_mode else None
    except ConfigurationError:
        normalized_mode = None

    plaintext_mode = _select_credentials_auth_mode(
        *filter_credentials_for_auth_mode(
            profile.api_key,
            profile.security_key,
            profile.oidc_token,
            auth_mode=normalized_mode,
        )
    )
    if plaintext_mode is not None:
        return store_status, "profile", plaintext_mode
    if store_status.source != "none":
        return store_status, store_status.source, store_status.auth_mode
    return store_status, "none", profile.auth_mode


def _handle_list(args: argparse.Namespace) -> None:
    """List all configured profiles in config.toml."""
    try:
        registry = load_config_registry()
    except ConfigurationError as exc:
        print_error(f"Error: {redact_cli_secrets(str(exc))}")
        sys.exit(1)

    resolved_format = resolve_output_format(getattr(args, "output_format", None), allow_csv=True)
    rows = []
    for name in registry.names():
        profile = registry.profiles[name]
        effective_tier, env_source = _resolve_profile_environment(profile)
        store_status, credential_source, _ = _resolve_profile_credential_status(profile)
        if resolved_format == "json":
            rows.append(
                {
                    "name": name,
                    "active": "*" if name == registry.active_profile else "",
                    "environment": effective_tier,
                    "environment_source": env_source,
                    "base_url": profile.base_url or "",
                    "study_key": profile.study_key or "",
                    "simulation_mode": profile.simulation_mode,
                    "credential_backend": store_status.backend,
                    "credential_state": store_status.state,
                    "credential_source": credential_source,
                }
            )
        else:
            rows.append(
                {
                    "name": name,
                    "active": "*" if name == registry.active_profile else "",
                    "environment": _format_environment_display(effective_tier, env_source),
                    "base_url": profile.base_url or "",
                    "study_key": profile.study_key or "",
                    "simulation_mode": profile.simulation_mode,
                    "credential_backend": store_status.backend,
                    "credential_state": store_status.state,
                    "credential_source": credential_source,
                }
            )
    display_list(
        rows,
        "profiles",
        "No profiles configured.",
        fields=[
            "name",
            "active",
            "environment",
            "base_url",
            "study_key",
            "simulation_mode",
            "credential_backend",
            "credential_state",
            "credential_source",
        ],
        output_format=resolved_format,
        interactive=False,
    )


def _handle_show(args: argparse.Namespace) -> None:
    """Display a single profile with all credential fields masked."""
    try:
        registry = load_config_registry()
        target_name: str | None = getattr(args, "name", None)
        if target_name is None:
            if not registry.active_profile:
                print_error(
                    "Error: No profile name provided and no active profile is set. "
                    "Pass a profile name or run 'imednet profile use <name>'."
                )
                sys.exit(1)
            target_name = registry.active_profile
        resolved_name, profile = registry.resolve_profile(target_name)
    except ConfigurationError as exc:
        print_error(f"Error: {redact_cli_secrets(str(exc))}")
        sys.exit(1)

    assert profile is not None
    redacted = profile.to_redacted_dict(active=(resolved_name == registry.active_profile))
    effective_tier, env_source = _resolve_profile_environment(profile)
    store_status, credential_source, resolved_auth_mode = _resolve_profile_credential_status(
        profile
    )
    redacted["environment"] = effective_tier
    redacted["environment_source"] = env_source
    redacted["credential_backend"] = store_status.backend
    redacted["credential_state"] = store_status.state
    redacted["credential_source"] = credential_source
    redacted["auth_mode"] = resolved_auth_mode
    resolved_format = resolve_output_format(getattr(args, "output_format", None), allow_csv=False)
    if resolved_format == "json":
        print(json.dumps(redacted, indent=2, sort_keys=True))
        return

    rows = [
        {"field": key, "value": "" if val is None else str(val)} for key, val in redacted.items()
    ]
    display_list(
        rows,
        f"profile '{profile.name}'",
        fields=["field", "value"],
        output_format="table",
        interactive=False,
    )


@dataclass(frozen=True)
class _CredentialStoreOptions:
    """Credential store backend and resolved vault unlock options."""

    backend: str | None = None
    vault_path: str | None = None
    vault_key: str | None = None
    vault_passphrase: str | None = None


def _store_profile_credentials(
    profile_name: str,
    credentials: Credentials,
    *,
    store_options: _CredentialStoreOptions | None = None,
    secret_stack: ExitStack | None = None,
) -> None:
    """Persist secret flags in the profile-scoped CredentialStore instead of config.toml."""
    cleaned_api = credentials.api_key.strip() if isinstance(credentials.api_key, str) else ""
    cleaned_sec = (
        credentials.security_key.strip() if isinstance(credentials.security_key, str) else ""
    )
    cleaned_oidc = credentials.oidc_token.strip() if isinstance(credentials.oidc_token, str) else ""
    if not cleaned_api and not cleaned_sec and not cleaned_oidc:
        return
    if not cleaned_oidc and (bool(cleaned_api) != bool(cleaned_sec)):
        raise ConfigurationError(
            "Both --api-key and --security-key are required to store API key credentials. "
            f"Run 'imednet auth login --profile {profile_name}' to configure credentials."
        )
    options = store_options or _CredentialStoreOptions()
    store = resolve_credential_store(
        backend=options.backend,
        vault_path=options.vault_path,
        vault_key=options.vault_key,
        vault_passphrase=options.vault_passphrase,
        profile=profile_name,
        for_write=True,
    )
    if store is None:
        raise ConfigurationError(
            "Plaintext secrets are not written to config.toml and no unlocked credential "
            f"store is available. Run 'imednet auth login --profile {profile_name}' instead."
        )
    with ExitStack() as local_stack:
        active_stack = secret_stack if secret_stack is not None else local_stack
        store = _unlock_vault_store_for_write(
            store,
            profile=profile_name,
            secret_stack=active_stack,
        )
        creds = (
            Credentials(oidc_token=cleaned_oidc)
            if cleaned_oidc
            else Credentials(api_key=cleaned_api, security_key=cleaned_sec)
        )
        store.set_credentials(creds)


def _resolve_add_secrets(
    args: argparse.Namespace,
    secret_stack: ExitStack,
) -> tuple[Credentials, _CredentialStoreOptions]:
    """Validate and resolve credential and vault unlock secrets for ``profile add``."""
    _validate_secret_stdin_args(args, _PROFILE_ADD_SECRET_FLAG_SPECS)
    api_key = _resolve_cli_secret(args, _PROFILE_API_KEY_SPEC)
    security_key = _resolve_cli_secret(args, _PROFILE_SECURITY_KEY_SPEC)
    oidc_token = _resolve_cli_secret(args, _PROFILE_OIDC_TOKEN_SPEC)
    vault_key = _resolve_cli_secret(args, _VAULT_KEY_SPEC)
    vault_passphrase = _resolve_cli_secret(args, _VAULT_PASSPHRASE_SPEC)
    secret_stack.enter_context(
        cli_secret_context(api_key, security_key, oidc_token, vault_key, vault_passphrase)
    )
    return (
        Credentials(api_key=api_key, security_key=security_key, oidc_token=oidc_token),
        _CredentialStoreOptions(
            backend=getattr(args, "backend", None),
            vault_path=getattr(args, "vault_path", None),
            vault_key=vault_key,
            vault_passphrase=vault_passphrase,
        ),
    )


def _parse_oidc_algorithms_arg(raw: str) -> tuple[str, ...] | None:
    parsed = tuple(item.strip() for item in raw.split(",") if item.strip())
    return parsed or None


def _resolve_env_var_name_arg(
    raw: str | None,
    *,
    flag: str,
    existing_value: str | None,
) -> str | None:
    """Validate an optional ``--*-env`` variable name flag with empty-string clear support."""
    if raw is None:
        return existing_value
    cleaned = raw.strip()
    if not cleaned:
        return None
    if not _ENV_VAR_NAME_RE.fullmatch(cleaned):
        raise ConfigurationError(
            f"{flag} must be a valid environment variable name "
            "(letters, digits, and underscores, not starting with a digit)."
        )
    return cleaned


def _resolve_auth_env_add_fields(
    args: argparse.Namespace,
    existing: ProfileConfig | None,
) -> tuple[str | None, str | None, str | None, str | None, str | None]:
    """Parse ``auth_mode``, ``env_file``, and ``*_env`` flags with clear/preserve support."""
    raw_auth_mode: str | None = getattr(args, "auth_mode", None)
    if raw_auth_mode is None:
        auth_mode = existing.auth_mode if existing else None
    elif not raw_auth_mode.strip():
        auth_mode = None
    else:
        normalized_mode = normalize_auth_mode(raw_auth_mode)
        auth_mode = canonical_auth_mode_cli_value(normalized_mode) if normalized_mode else None

    raw_env_file: str | None = getattr(args, "env_file", None)
    if raw_env_file is None:
        env_file = existing.env_file if existing else None
    else:
        cleaned_env_file = raw_env_file.strip()
        if "\x00" in cleaned_env_file:
            raise ConfigurationError("--env-file must not contain NUL bytes.")
        env_file = cleaned_env_file or None

    api_key_env = _resolve_env_var_name_arg(
        getattr(args, "api_key_env", None),
        flag="--api-key-env",
        existing_value=existing.api_key_env if existing else None,
    )
    security_key_env = _resolve_env_var_name_arg(
        getattr(args, "security_key_env", None),
        flag="--security-key-env",
        existing_value=existing.security_key_env if existing else None,
    )
    oidc_token_env = _resolve_env_var_name_arg(
        getattr(args, "oidc_token_env", None),
        flag="--oidc-token-env",
        existing_value=existing.oidc_token_env if existing else None,
    )
    return auth_mode, env_file, api_key_env, security_key_env, oidc_token_env


def _resolve_oidc_add_fields(
    args: argparse.Namespace,
    existing: ProfileConfig | None,
) -> tuple[str | None, str | None, str | None, tuple[str, ...] | None, str | None, float | None]:
    """Parse OIDC verification CLI flags while preserving existing profile values when omitted."""
    raw_leeway: float | None = getattr(args, "oidc_leeway", None)
    if raw_leeway is not None and (
        isinstance(raw_leeway, bool) or not math.isfinite(raw_leeway) or raw_leeway < 0
    ):
        raise ConfigurationError("--oidc-leeway must be a non-negative finite number.")

    raw_issuer: str | None = getattr(args, "oidc_issuer", None)
    raw_audience: str | None = getattr(args, "oidc_audience", None)
    raw_jwks_url: str | None = getattr(args, "oidc_jwks_url", None)
    raw_algorithms: str | None = getattr(args, "oidc_algorithms", None)
    raw_public_key_env: str | None = getattr(args, "oidc_public_key_env", None)

    oidc_issuer = (
        raw_issuer.strip() or None
        if raw_issuer is not None
        else (existing.oidc_issuer if existing else None)
    )
    oidc_audience = (
        raw_audience.strip() or None
        if raw_audience is not None
        else (existing.oidc_audience if existing else None)
    )
    oidc_jwks_url = (
        raw_jwks_url.strip() or None
        if raw_jwks_url is not None
        else (existing.oidc_jwks_url if existing else None)
    )
    oidc_algorithms = (
        _parse_oidc_algorithms_arg(raw_algorithms)
        if raw_algorithms is not None
        else (existing.oidc_algorithms if existing else None)
    )
    oidc_public_key_env = (
        raw_public_key_env.strip() or None
        if raw_public_key_env is not None
        else (existing.oidc_public_key_env if existing else None)
    )
    oidc_leeway = (
        float(raw_leeway)
        if raw_leeway is not None
        else (existing.oidc_leeway if existing else None)
    )
    return (
        oidc_issuer,
        oidc_audience,
        oidc_jwks_url,
        oidc_algorithms,
        oidc_public_key_env,
        oidc_leeway,
    )


def _resolve_environment_add_field(
    args: argparse.Namespace,
    existing: ProfileConfig | None,
) -> str | None:
    """Parse ``--environment`` and ``--clear-environment`` with preserve/clear support."""
    raw_environment: str | None = getattr(args, "environment", None)
    clear_environment = bool(getattr(args, "clear_environment", False))
    if raw_environment is not None and clear_environment:
        raise ConfigurationError("Cannot combine --environment with --clear-environment.")
    if clear_environment:
        return None
    if raw_environment is None:
        return existing.environment if existing else None
    return normalize_environment_tier(raw_environment)


def _handle_add(args: argparse.Namespace) -> None:
    """Add or update a named profile in config.toml."""
    name = str(args.name).strip()
    if not name:
        print_error("Error: Profile name must not be empty.")
        sys.exit(1)

    study_key: str | None = getattr(args, "study_key", None)
    if study_key is not None:
        study_key = study_key.strip() or None
        if study_key is not None:
            validate_cli_path_segment(study_key, name="study_key")

    timeout: float | None = getattr(args, "timeout", None)
    if timeout is not None and timeout <= 0:
        print_error("Error: --timeout must be a positive number.")
        sys.exit(1)

    raw_policy: str | None = getattr(args, "result_resolution_policy", None)
    policy_str: str | None = None
    if raw_policy is not None:
        try:
            policy_str = parse_result_resolution_policy(raw_policy).value
        except ConfigurationError as exc:
            print_error(f"Error: {redact_cli_secrets(str(exc))}")
            sys.exit(1)

    with ExitStack() as secret_stack:
        secret_stack.enter_context(
            cli_secret_context(
                getattr(args, "api_key", None),
                getattr(args, "security_key", None),
                getattr(args, "oidc_token", None),
                getattr(args, "vault_key", None),
                getattr(args, "vault_passphrase", None),
            )
        )
        try:
            credentials, store_options = _resolve_add_secrets(args, secret_stack)

            registry = load_config_registry()
            existing = registry.get(name)
            environment = _resolve_environment_add_field(args, existing)
            (
                auth_mode,
                env_file,
                api_key_env,
                security_key_env,
                oidc_token_env,
            ) = _resolve_auth_env_add_fields(args, existing)
            (
                oidc_issuer,
                oidc_audience,
                oidc_jwks_url,
                oidc_algorithms,
                oidc_public_key_env,
                oidc_leeway,
            ) = _resolve_oidc_add_fields(args, existing)
            register_cli_secret_env_vars(
                api_key_env,
                security_key_env,
                oidc_token_env,
                oidc_public_key_env,
            )
            profile = ProfileConfig(
                name=name,
                base_url=(
                    args.base_url.strip() or None
                    if args.base_url is not None
                    else (existing.base_url if existing else None)
                ),
                study_key=(
                    study_key
                    if args.study_key is not None
                    else (existing.study_key if existing else None)
                ),
                timeout=(
                    timeout if timeout is not None else (existing.timeout if existing else None)
                ),
                strict_mode=(
                    args.strict_mode
                    if args.strict_mode is not None
                    else (existing.strict_mode if existing else None)
                ),
                simulation_mode=(
                    args.simulation_mode
                    if args.simulation_mode is not None
                    else (existing.simulation_mode if existing else None)
                ),
                result_resolution_policy=(
                    policy_str
                    if policy_str is not None
                    else (existing.result_resolution_policy if existing else None)
                ),
                environment=environment,
                auth_mode=auth_mode,
                env_file=env_file,
                api_key_env=api_key_env,
                security_key_env=security_key_env,
                oidc_token_env=oidc_token_env,
                oidc_issuer=oidc_issuer,
                oidc_audience=oidc_audience,
                oidc_jwks_url=oidc_jwks_url,
                oidc_algorithms=oidc_algorithms,
                oidc_public_key_env=oidc_public_key_env,
                oidc_leeway=oidc_leeway,
            )
            _store_profile_credentials(
                name,
                credentials,
                store_options=store_options,
                secret_stack=secret_stack,
            )
            updated = upsert_profile(profile, activate=bool(getattr(args, "use", False)))
            if bool(getattr(args, "use", False)) and updated.active_profile == name:
                _sync_session_active_profile(name)
        except ConfigurationError as exc:
            print_error(f"Error: {redact_cli_secrets(str(exc))}")
            sys.exit(1)
        except Exception as exc:
            detail = redact_cli_secrets(str(exc)) or type(exc).__name__
            print_error(f"Error: {detail}")
            sys.exit(1)

    action = "Updated" if existing is not None else "Saved"
    suffix = " (active)" if updated.active_profile == name else ""
    print(f"{action} profile '{name}'{suffix} in {updated.source_path}")


def _sync_session_active_profile(profile_name: str) -> None:
    """Best-effort synchronization of SessionStateStore active_profile on profile activation."""
    import contextlib

    from imednet.cli.utils.profiles import SessionStateStore

    with contextlib.suppress(OSError):
        SessionStateStore().record_active_profile(profile_name)


def _sync_session_clear_active_profile() -> str | None:
    """Best-effort clearing of SessionStateStore active_profile on profile clear."""
    import contextlib

    from imednet.cli.utils.profiles import SessionStateStore

    with contextlib.suppress(OSError):
        return SessionStateStore().clear_active_profile()
    return None


def _sync_session_remove_profile(profile_name: str) -> None:
    """Best-effort removal of a deleted profile from SessionStateStore."""
    import contextlib

    from imednet.cli.utils.profiles import SessionStateStore

    with contextlib.suppress(OSError):
        SessionStateStore().remove_profile(profile_name)


def _handle_use(args: argparse.Namespace) -> None:
    """Switch the active profile in config.toml."""
    try:
        cleaned = _validate_profile_name(args.name)
        registry = load_config_registry()
        target_profile = registry.get(cleaned)
        if target_profile is None:
            raise ConfigurationError(
                f"Profile {cleaned!r} is not defined in '{registry.source_path}'"
            )
    except ConfigurationError as exc:
        print_error(f"Error: {redact_cli_secrets(str(exc))}")
        sys.exit(1)

    effective_sim = (
        bool(target_profile.simulation_mode)
        or getattr(args, "simulation", None) is True
        or parse_bool(os.environ.get(SIMULATION_MODE_ENV, "false"), strict=False)
    )
    effective_tier = infer_environment_tier(
        target_profile.base_url,
        simulation=effective_sim,
        explicit=target_profile.environment,
    )
    endpoint_display = sanitize_endpoint_display(target_profile.base_url or DEFAULT_BASE_URL)
    is_prod_confirmed = require_prod_confirmation(
        ProdConfirmationRequest(
            tier=effective_tier,
            action_description="switching active profile",
            endpoint=endpoint_display,
            profile_name=target_profile.name,
            confirm_prod=bool(getattr(args, "confirm_prod", False)),
            no_interactive=bool(getattr(args, "no_interactive", False)),
            output_format=getattr(args, "output_format", None),
        )
    )

    try:
        updated = set_active_profile(cleaned)
    except ConfigurationError as exc:
        print_error(f"Error: {redact_cli_secrets(str(exc))}")
        sys.exit(1)
    if updated.active_profile:
        _sync_session_active_profile(updated.active_profile)
    if is_prod_confirmed:
        print(f"Active profile set to '{updated.active_profile}' (PROD: {endpoint_display}).")
    else:
        print(f"Active profile set to '{updated.active_profile}'.")


def _handle_clear(args: argparse.Namespace) -> None:
    """Clear the active profile in config.toml without deleting saved profiles or credentials."""
    del args
    try:
        _, previous = clear_active_profile()
    except ConfigurationError as exc:
        print_error(f"Error: {redact_cli_secrets(str(exc))}")
        sys.exit(1)

    session_previous = _sync_session_clear_active_profile()
    cleared_profile = previous or session_previous

    if cleared_profile is not None:
        print(f"Cleared active profile '{cleared_profile}'. No profile is currently active.")
    else:
        print("No active profile is set.")


def _handle_remove(args: argparse.Namespace) -> None:
    """Remove a named profile from config.toml and optionally purge its stored credentials."""
    raw_vault_key: str | None = getattr(args, "vault_key", None)
    raw_vault_passphrase: str | None = getattr(args, "vault_passphrase", None)
    keep_credentials = bool(getattr(args, "keep_credentials", False))

    with ExitStack() as secret_stack:
        secret_stack.enter_context(cli_secret_context(raw_vault_key, raw_vault_passphrase))
        try:
            _validate_secret_stdin_args(args, _VAULT_UNLOCK_FLAG_SPECS)
            cleaned = _validate_profile_name(args.name)
            registry = load_config_registry()
            if cleaned not in registry.profiles:
                raise ConfigurationError(
                    f"Profile {cleaned!r} is not defined in '{registry.source_path}'"
                )

            vault_key = _resolve_cli_secret(args, _VAULT_KEY_SPEC)
            vault_passphrase = _resolve_cli_secret(args, _VAULT_PASSPHRASE_SPEC)
            secret_stack.enter_context(cli_secret_context(vault_key, vault_passphrase))

            cleared_backend: str | None = None
            had_vault_file = True
            if not keep_credentials:
                store = resolve_credential_store(
                    backend=getattr(args, "backend", None),
                    vault_path=getattr(args, "vault_path", None),
                    vault_key=vault_key,
                    vault_passphrase=vault_passphrase,
                    profile=cleaned,
                    for_write=False,
                )
                if isinstance(store, EncryptedFileCredentialStore):
                    had_vault_file = store.path.exists()
                cleared_store = _clear_credential_store_entry(
                    store,
                    profile=cleaned,
                    secret_stack=secret_stack,
                    non_interactive_error=(
                        "Encrypted vault requires unlock material to purge stored credentials "
                        "in non-interactive sessions. Pass --vault-key-stdin or "
                        f"--vault-passphrase-stdin, set {VAULT_KEY_ENV} or "
                        f"{VAULT_PASSPHRASE_ENV}, or pass --keep-credentials to remove only "
                        "the config.toml entry."
                    ),
                )
                if cleared_store is not None:
                    cleared_backend = _describe_store_backend(cleared_store)

            remove_profile(cleaned)
            _sync_session_remove_profile(cleaned)
        except ConfigurationError as exc:
            print_error(f"Error: {redact_cli_secrets(str(exc))}")
            sys.exit(1)
        except Exception as exc:
            detail = redact_cli_secrets(str(exc)) or type(exc).__name__
            print_error(f"Error: {detail}")
            sys.exit(1)

    if keep_credentials:
        print(f"Removed profile '{cleaned}' (stored credentials kept intact).")
    elif cleared_backend is None:
        print(f"Removed profile '{cleaned}' (no persistent credential store configured).")
    elif cleared_backend == "vault" and not had_vault_file:
        print(f"Removed profile '{cleaned}' (no stored credentials found in vault backend).")
    else:
        print(
            f"Removed profile '{cleaned}' and cleared stored credentials from "
            f"{cleared_backend} backend."
        )


def _register_add_subparser(
    profile_sub: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    """Register the ``profile add`` subcommand and its options."""
    add_parser = profile_sub.add_parser("add", help="Add or update a named profile.")
    add_parser.add_argument("name", help="Name of the profile to create or update.")
    add_parser.add_argument(
        "--base-url", dest="base_url", default=None, help="iMednet API base URL."
    )
    add_parser.add_argument(
        "--environment",
        dest="environment",
        default=None,
        help="Explicit environment tier (PROD, UAT, STAGING, or SIM; aliases accepted).",
    )
    add_parser.add_argument(
        "--clear-environment",
        dest="clear_environment",
        action="store_true",
        default=False,
        help="Clear any explicit environment tier and revert to URL-based inference.",
    )
    add_parser.add_argument(
        "--api-key",
        dest="api_key",
        default=None,
        help="Deprecated: iMednet API key. Prefer --api-key-stdin or 'imednet auth login'.",
    )
    add_parser.add_argument(
        "--api-key-stdin",
        dest="api_key_stdin",
        action="store_true",
        default=False,
        help="Read the iMednet API key from standard input.",
    )
    add_parser.add_argument(
        "--security-key",
        dest="security_key",
        default=None,
        help=(
            "Deprecated: iMednet security key. Prefer --security-key-stdin or 'imednet auth login'."
        ),
    )
    add_parser.add_argument(
        "--security-key-stdin",
        dest="security_key_stdin",
        action="store_true",
        default=False,
        help="Read the iMednet security key from standard input.",
    )
    add_parser.add_argument(
        "--oidc-token",
        dest="oidc_token",
        default=None,
        help="Deprecated: OIDC bearer token. Prefer --oidc-token-stdin or 'imednet auth login'.",
    )
    add_parser.add_argument(
        "--oidc-token-stdin",
        dest="oidc_token_stdin",
        action="store_true",
        default=False,
        help="Read the OIDC bearer token from standard input.",
    )
    _add_credential_store_args(add_parser)
    add_parser.add_argument(
        "--auth-mode",
        dest="auth_mode",
        default=None,
        help="Authentication mode for this profile (api-key, oidc, or sim; pass '' to clear).",
    )
    add_parser.add_argument(
        "--env-file",
        dest="env_file",
        default=None,
        help="Path to a dotenv file for this profile (pass '' to clear).",
    )
    add_parser.add_argument(
        "--api-key-env",
        dest="api_key_env",
        default=None,
        help="Environment variable name holding the API key (pass '' to clear).",
    )
    add_parser.add_argument(
        "--security-key-env",
        dest="security_key_env",
        default=None,
        help="Environment variable name holding the security key (pass '' to clear).",
    )
    add_parser.add_argument(
        "--oidc-token-env",
        dest="oidc_token_env",
        default=None,
        help="Environment variable name holding the OIDC bearer token (pass '' to clear).",
    )
    add_parser.add_argument(
        "--oidc-issuer",
        dest="oidc_issuer",
        default=None,
        help="Expected OIDC JWT issuer (iss) claim.",
    )
    add_parser.add_argument(
        "--oidc-audience",
        dest="oidc_audience",
        default=None,
        help="Expected OIDC JWT audience (aud) claim.",
    )
    add_parser.add_argument(
        "--oidc-jwks-url",
        dest="oidc_jwks_url",
        default=None,
        help="HTTPS JWKS URL for OIDC token verification.",
    )
    add_parser.add_argument(
        "--oidc-algorithms",
        dest="oidc_algorithms",
        default=None,
        help="Comma-separated allowed OIDC JWS signing algorithms (e.g. RS256,ES256).",
    )
    add_parser.add_argument(
        "--oidc-public-key-env",
        dest="oidc_public_key_env",
        default=None,
        help="Environment variable name holding the OIDC verification public key.",
    )
    add_parser.add_argument(
        "--oidc-leeway",
        dest="oidc_leeway",
        type=float,
        default=None,
        help="Clock skew leeway in seconds for OIDC token verification (non-negative).",
    )
    add_parser.add_argument(
        "--study-key", dest="study_key", default=None, help="Default study key for this profile."
    )
    add_parser.add_argument(
        "--timeout",
        dest="timeout",
        type=float,
        default=None,
        help="HTTP request timeout (seconds).",
    )
    add_parser.add_argument(
        "--strict-mode",
        dest="strict_mode",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable strict validation mode.",
    )
    add_parser.add_argument(
        "--simulation-mode",
        dest="simulation_mode",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable offline simulation mode.",
    )
    add_parser.add_argument(
        "--result-resolution-policy",
        dest="result_resolution_policy",
        choices=tuple(member.value for member in ResultResolutionPolicy),
        default=None,
        help="Policy for resolving terminal job resultUrl payloads.",
    )
    add_parser.add_argument(
        "--use",
        dest="use",
        action="store_true",
        default=False,
        help="Also set this profile as the active profile.",
    )
    add_parser.set_defaults(func=_handle_add)


def setup_parser(subparsers: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Register the ``profile`` CLI command group."""
    parser = subparsers.add_parser("profile", help="Manage named configuration profiles.")
    profile_sub = parser.add_subparsers(dest="profile_command")

    list_parser = profile_sub.add_parser("list", help="List configured profiles.")
    add_output_format(list_parser, allow_csv=True)
    list_parser.set_defaults(func=_handle_list)

    show_parser = profile_sub.add_parser(
        "show", help="Show details for a profile (secrets masked)."
    )
    show_parser.add_argument(
        "name",
        nargs="?",
        default=None,
        help="Profile name (defaults to the active profile).",
    )
    add_output_format(show_parser, allow_csv=False)
    show_parser.set_defaults(func=_handle_show)

    _register_add_subparser(profile_sub)

    use_parser = profile_sub.add_parser("use", help="Set the active profile.")
    use_parser.add_argument("name", help="Name of the profile to activate.")
    add_confirm_prod_arg(use_parser)
    use_parser.set_defaults(func=_handle_use)

    clear_parser = profile_sub.add_parser(
        "clear",
        help="Clear the active profile without deleting saved profiles or credentials.",
    )
    clear_parser.set_defaults(func=_handle_clear)

    remove_parser = profile_sub.add_parser(
        "remove", help="Remove a named profile and purge its stored credentials."
    )
    remove_parser.add_argument("name", help="Name of the profile to remove.")
    remove_parser.add_argument(
        "--keep-credentials",
        dest="keep_credentials",
        action="store_true",
        default=False,
        help="Remove only the config.toml entry and leave stored credentials intact.",
    )
    _add_credential_store_args(
        remove_parser,
        backend_help=(
            "Credential store backend to clear (default: IMEDNET_CREDENTIAL_BACKEND or auto)."
        ),
    )
    remove_parser.set_defaults(func=_handle_remove)
