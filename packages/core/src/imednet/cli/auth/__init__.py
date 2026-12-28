"""CLI commands for managing persistent iMednet authentication credentials."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Any

from imednet._profile_resolution import (
    NormalizedAuthMode,
    ProfileResolutionOptions,
    ProfileResolutionSpec,
    filter_credentials_for_auth_mode,
    resolve_profile_auth,
)
from imednet.auth.credentials import Credentials, CredentialStore
from imednet.auth.stores import (
    CREDENTIAL_BACKEND_ENV,
    VAULT_KEY_ENV,
    VAULT_PASSPHRASE_ENV,
    EncryptedFileCredentialStore,
    KeyringCredentialStore,
    default_vault_path,
    resolve_credential_store,
)
from imednet.config import _read_credential_source, get_dotenv_context
from imednet.errors.validation import ConfigurationError
from imednet.profiles import (
    PROFILE_ENV,
    ProfileConfig,
    _validate_profile_name,
    load_config_registry,
)
from imednet.utils.validators import parse_bool

from ..decorators import (
    cli_secret_context,
    redact_cli_secrets,
    register_cli_secret_env_vars,
    set_active_profile_secrets,
)
from ..utils.args import add_output_format, resolve_output_format
from ..utils.output import emit_json, print_error, write_stdout
from ..utils.terminal import SIMULATION_MODE_ENV, supports_interactive_stdin


@dataclass(frozen=True)
class _SecretInputSpec:
    """Metadata describing one CLI secret flag, stdin option, env var, and prompt."""

    flag_attr: str
    flag_name: str
    stdin_attr: str
    stdin_flag: str
    label: str
    env_var: str | None = None
    hint_env_var: str | None = None
    prompt: str | None = None


_API_KEY_SPEC = _SecretInputSpec(
    flag_attr="api_key",
    flag_name="--api-key",
    stdin_attr="api_key_stdin",
    stdin_flag="--api-key-stdin",
    label="API key",
    env_var="IMEDNET_API_KEY",
    prompt="iMednet API Key: ",
)
_SECURITY_KEY_SPEC = _SecretInputSpec(
    flag_attr="security_key",
    flag_name="--security-key",
    stdin_attr="security_key_stdin",
    stdin_flag="--security-key-stdin",
    label="security key",
    env_var="IMEDNET_SECURITY_KEY",
    prompt="iMednet Security Key: ",
)
_OIDC_TOKEN_SPEC = _SecretInputSpec(
    flag_attr="oidc_token",
    flag_name="--oidc-token",
    stdin_attr="oidc_token_stdin",
    stdin_flag="--oidc-token-stdin",
    label="OIDC token",
    env_var="IMEDNET_OIDC_TOKEN",
    prompt="OIDC Bearer Token: ",
)
_VAULT_KEY_SPEC = _SecretInputSpec(
    flag_attr="vault_key",
    flag_name="--vault-key",
    stdin_attr="vault_key_stdin",
    stdin_flag="--vault-key-stdin",
    label="vault key",
    hint_env_var=VAULT_KEY_ENV,
)
_VAULT_PASSPHRASE_SPEC = _SecretInputSpec(
    flag_attr="vault_passphrase",
    flag_name="--vault-passphrase",
    stdin_attr="vault_passphrase_stdin",
    stdin_flag="--vault-passphrase-stdin",
    label="vault passphrase",
    hint_env_var=VAULT_PASSPHRASE_ENV,
)

_LOGIN_SECRET_FLAG_SPECS: tuple[_SecretInputSpec, ...] = (
    _API_KEY_SPEC,
    _SECURITY_KEY_SPEC,
    _OIDC_TOKEN_SPEC,
    _VAULT_KEY_SPEC,
    _VAULT_PASSPHRASE_SPEC,
)


def _prompt_secret(prompt: str) -> str:
    """Prompt for a masked secret value on an interactive TTY."""
    if not supports_interactive_stdin():
        raise ConfigurationError(
            "Interactive TTY required to prompt for credentials; pass flags or set "
            "environment variables in non-interactive sessions."
        )
    return getpass.getpass(prompt).strip()


def _validate_secret_stdin_args(
    args: argparse.Namespace,
    specs: Sequence[_SecretInputSpec],
) -> None:
    """Reject conflicting flag/stdin pairs and multiple ``--*-stdin`` flags."""
    enabled_stdin_flags: list[str] = []
    for spec in specs:
        use_stdin = bool(getattr(args, spec.stdin_attr, False))
        raw_flag = getattr(args, spec.flag_attr, None)
        if use_stdin and raw_flag is not None:
            raise ConfigurationError(f"Cannot combine {spec.flag_name} with {spec.stdin_flag}.")
        if use_stdin:
            enabled_stdin_flags.append(spec.stdin_flag)

    if len(enabled_stdin_flags) > 1:
        flags_list = ", ".join(enabled_stdin_flags)
        raise ConfigurationError(
            f"Cannot combine multiple stdin secret flags ({flags_list}); "
            "standard input provides only one stream."
        )


def _resolve_cli_secret(
    args: argparse.Namespace,
    spec: _SecretInputSpec,
) -> str | None:
    """Resolve one CLI secret from a flag, ``--*-stdin``, env var, or TTY prompt."""
    raw_flag: str | None = getattr(args, spec.flag_attr, None)
    use_stdin = bool(getattr(args, spec.stdin_attr, False))
    if use_stdin and raw_flag is not None:
        raise ConfigurationError(f"Cannot combine {spec.flag_name} with {spec.stdin_flag}.")

    effective_hint_env = spec.hint_env_var if spec.hint_env_var is not None else spec.env_var
    if raw_flag is not None:
        alternatives = (
            f"{spec.stdin_flag} or {effective_hint_env}" if effective_hint_env else spec.stdin_flag
        )
        print_error(
            f"Warning: Passing {spec.label} via {spec.flag_name} is deprecated and exposes "
            f"secrets in process listings; use {alternatives} instead."
        )
        return raw_flag

    if use_stdin:
        stdin_value = sys.stdin.read().rstrip("\r\n")
        if not stdin_value.strip():
            hint = (
                f"Pipe the {spec.label} or set {effective_hint_env}."
                if effective_hint_env
                else f"Pipe the {spec.label} on stdin."
            )
            raise ConfigurationError(
                f"No {spec.label} provided on stdin for {spec.stdin_flag}. {hint}"
            )
        return stdin_value

    if spec.env_var is not None:
        env_value = os.environ.get(spec.env_var, "").strip()
        if env_value:
            return env_value

    if spec.prompt is not None:
        return _prompt_secret(spec.prompt)

    return None


def _resolve_target_profile(
    args: argparse.Namespace,
    *,
    strict_profile: bool = False,
) -> tuple[str | None, ProfileConfig | None]:
    """Resolve target profile from ``--profile``, ``IMEDNET_PROFILE``, or ``active_profile``."""
    raw_profile = getattr(args, "profile", None)
    requested_profile = raw_profile.strip() or None if isinstance(raw_profile, str) else None
    if requested_profile is None:
        env_profile = os.getenv(PROFILE_ENV, "").strip()
        requested_profile = env_profile or None

    registry = load_config_registry()
    registry_configured = registry.source_path is not None and registry.source_path.exists()

    if requested_profile is None and registry.active_profile is not None:
        if strict_profile:
            return registry.resolve_profile()
        return registry.active_profile, registry.get(registry.active_profile)

    if requested_profile is None:
        dotenv_profile = get_dotenv_context().get(PROFILE_ENV, "").strip()
        requested_profile = dotenv_profile or None

    if requested_profile is None:
        return None, None

    validated = _validate_profile_name(requested_profile)
    if strict_profile and registry_configured:
        return registry.resolve_profile(validated)
    return validated, registry.get(validated)


def _select_profile_auth_mode(
    api_key: str | None,
    security_key: str | None,
    oidc_token: str | None,
) -> str | None:
    """Return ``'oidc'``, ``'api-key'``, or ``None`` for a single filtered credential tier."""
    if oidc_token:
        return "oidc"
    if api_key and security_key:
        return "api-key"
    return None


def _resolve_profile_status_auth(
    selected_profile: ProfileConfig,
) -> tuple[bool, str | None, str | None, bool, NormalizedAuthMode | None]:
    """Resolve ``(simulation, active_source, auth_mode, has_partial, normalized_mode)``."""
    register_cli_secret_env_vars(*selected_profile.secret_env_vars)
    resolved = resolve_profile_auth(
        ProfileResolutionSpec.from_profile_config(selected_profile),
        ProfileResolutionOptions(
            read_credential_source=_read_credential_source,
            persistent_store_loader=None,
            allow_cwd_dotenv=False,
            env_precedence="shell_first",
        ),
    )
    set_active_profile_secrets(
        resolved.api_key,
        resolved.security_key,
        resolved.oidc_token,
        selected_profile.api_key,
        selected_profile.security_key,
        selected_profile.oidc_token,
    )
    if resolved.effective_simulation:
        return True, "simulation", "simulation", False, resolved.normalized_auth_mode

    mode = _select_profile_auth_mode(
        resolved.api_key,
        resolved.security_key,
        resolved.oidc_token,
    )
    if mode is not None and resolved.source in {"environment", "profile"}:
        return False, resolved.source, mode, False, resolved.normalized_auth_mode
    has_partial = any((resolved.api_key, resolved.security_key, resolved.oidc_token))
    return False, None, None, has_partial, resolved.normalized_auth_mode


def _resolve_store_for_command(
    args: argparse.Namespace,
    *,
    profile: str | None = None,
    for_write: bool = False,
    vault_key: str | None = None,
    vault_passphrase: str | None = None,
) -> CredentialStore | None:
    """Resolve a persistent credential store from CLI flags and environment."""
    return resolve_credential_store(
        backend=getattr(args, "backend", None),
        vault_path=getattr(args, "vault_path", None),
        vault_key=vault_key if vault_key is not None else getattr(args, "vault_key", None),
        vault_passphrase=(
            vault_passphrase
            if vault_passphrase is not None
            else getattr(args, "vault_passphrase", None)
        ),
        profile=profile,
        for_write=for_write,
    )


def _is_mapping_configured(mapping: Mapping[str, str], var_name: str) -> bool:
    """Return True when *var_name* is set to a non-empty value in *mapping*."""
    return bool(mapping.get(var_name, "").strip())


def _is_env_configured(var_name: str) -> bool:
    """Return True when *var_name* is set to a non-empty value in the environment."""
    return _is_mapping_configured(os.environ, var_name)


def _describe_store_backend(store: CredentialStore | None) -> str:
    """Return a human-readable backend identifier without exposing secrets."""
    if isinstance(store, KeyringCredentialStore):
        return "keyring"
    if isinstance(store, EncryptedFileCredentialStore):
        return "vault"
    return "none"


def _clear_credential_store_entry(
    store: CredentialStore | None,
    *,
    profile: str | None,
    secret_stack: ExitStack,
    non_interactive_error: str,
) -> CredentialStore | None:
    """Clear a single credential slot, prompting once for a locked vault on an interactive TTY."""
    if store is None:
        return None
    if (
        isinstance(store, EncryptedFileCredentialStore)
        and store.path.exists()
        and not store.has_unlock_material()
    ):
        if not supports_interactive_stdin():
            raise ConfigurationError(non_interactive_error)
        passphrase = _prompt_secret("Vault passphrase: ")
        secret_stack.enter_context(cli_secret_context(passphrase))
        if not passphrase:
            raise ConfigurationError("Vault passphrase cannot be empty.")
        store = EncryptedFileCredentialStore(
            path=store.path,
            passphrase=passphrase,
            profile=profile,
        )
    store.clear()
    return store


def _add_credential_store_clear_args(parser: argparse.ArgumentParser) -> None:
    """Register credential backend and vault unlock flags for clearing stored credentials."""
    parser.add_argument(
        "--backend",
        choices=("auto", "keyring", "vault"),
        default=None,
        help="Credential store backend to clear (default: IMEDNET_CREDENTIAL_BACKEND or auto).",
    )
    parser.add_argument(
        "--vault-path",
        default=None,
        help="Override path for the encrypted local credential vault.",
    )
    parser.add_argument(
        "--vault-key",
        default=None,
        help=f"Fernet key for unlocking the local vault (or set {VAULT_KEY_ENV}).",
    )
    parser.add_argument(
        "--vault-passphrase",
        default=None,
        help=f"Passphrase for unlocking the local vault (or set {VAULT_PASSPHRASE_ENV}).",
    )


def _infer_login_auth_mode(args: argparse.Namespace) -> str:
    """Infer login auth mode from explicit flag, credential flags, or environment."""
    auth_mode: str | None = getattr(args, "auth_mode", None)
    if auth_mode is not None:
        return auth_mode
    if getattr(args, "oidc_token", None) is not None or bool(
        getattr(args, "oidc_token_stdin", False)
    ):
        return "oidc"
    if (
        getattr(args, "api_key", None) is not None
        or getattr(args, "security_key", None) is not None
        or bool(getattr(args, "api_key_stdin", False))
        or bool(getattr(args, "security_key_stdin", False))
    ):
        return "api-key"
    if _is_env_configured("IMEDNET_OIDC_TOKEN") and not (
        _is_env_configured("IMEDNET_API_KEY") or _is_env_configured("IMEDNET_SECURITY_KEY")
    ):
        return "oidc"
    return "api-key"


def _cmd_login(args: argparse.Namespace) -> None:
    """Persist API key/security key or OIDC token into the active credential store."""
    resolved_format = resolve_output_format(getattr(args, "output_format", None))
    raw_api_key: str | None = getattr(args, "api_key", None)
    raw_security_key: str | None = getattr(args, "security_key", None)
    raw_oidc_token: str | None = getattr(args, "oidc_token", None)
    raw_vault_key: str | None = getattr(args, "vault_key", None)
    raw_vault_passphrase: str | None = getattr(args, "vault_passphrase", None)

    with ExitStack() as secret_stack:
        secret_stack.enter_context(
            cli_secret_context(
                raw_api_key,
                raw_security_key,
                raw_oidc_token,
                raw_vault_key,
                raw_vault_passphrase,
            )
        )
        try:
            _validate_secret_stdin_args(args, _LOGIN_SECRET_FLAG_SPECS)

            vault_key = _resolve_cli_secret(args, _VAULT_KEY_SPEC)
            vault_passphrase = _resolve_cli_secret(args, _VAULT_PASSPHRASE_SPEC)
            secret_stack.enter_context(cli_secret_context(vault_key, vault_passphrase))

            target_profile, _ = _resolve_target_profile(args)
            store = _resolve_store_for_command(
                args,
                profile=target_profile,
                for_write=True,
                vault_key=vault_key,
                vault_passphrase=vault_passphrase,
            )
            if store is None:
                raise ConfigurationError(
                    "No persistent credential backend is available. Install "
                    "'imednet[keyring]' for OS keyring support or 'imednet[crypto]' "
                    "for encrypted vault fallback."
                )

            auth_mode = _infer_login_auth_mode(args)
            if auth_mode == "oidc":
                oidc_token = _resolve_cli_secret(args, _OIDC_TOKEN_SPEC)
                if not oidc_token:
                    raise ConfigurationError("OIDC token cannot be empty.")
                creds = Credentials(oidc_token=oidc_token)
            else:
                api_key = _resolve_cli_secret(args, _API_KEY_SPEC)
                security_key = _resolve_cli_secret(args, _SECURITY_KEY_SPEC)
                if not api_key or not security_key:
                    raise ConfigurationError("Both API key and security key are required.")
                creds = Credentials(api_key=api_key, security_key=security_key)

            secret_stack.enter_context(
                cli_secret_context(creds.api_key, creds.security_key, creds.oidc_token)
            )
            if isinstance(store, EncryptedFileCredentialStore) and not store.has_unlock_material():
                if not supports_interactive_stdin():
                    raise ConfigurationError(
                        "Encrypted vault requires a key or passphrase in non-interactive "
                        f"sessions. Set {VAULT_KEY_ENV} or {VAULT_PASSPHRASE_ENV}."
                    )
                passphrase = _prompt_secret("Vault passphrase: ")
                confirm = _prompt_secret("Confirm vault passphrase: ")
                secret_stack.enter_context(cli_secret_context(passphrase, confirm))
                if not passphrase:
                    raise ConfigurationError("Vault passphrase cannot be empty.")
                if passphrase != confirm:
                    raise ConfigurationError("Vault passphrases do not match.")
                store = EncryptedFileCredentialStore(
                    path=store.path,
                    passphrase=passphrase,
                    profile=target_profile,
                )
                store.set_credentials(creds)
            else:
                store.set_credentials(creds)

            backend_name = _describe_store_backend(store)
            item: dict[str, Any] = {
                "action": "login",
                "backend": backend_name,
                "auth_mode": auth_mode,
                "profile": target_profile,
                "stored": True,
            }
            if isinstance(store, EncryptedFileCredentialStore):
                item["vault_path"] = str(store.path)
                item["permissions"] = store.file_mode_octal()

            if resolved_format == "json":
                emit_json([item], "auth")
                return

            profile_suffix = f" for profile '{target_profile}'" if target_profile else ""
            if isinstance(store, EncryptedFileCredentialStore):
                write_stdout(
                    f"Credentials saved{profile_suffix} to encrypted vault "
                    f"({store.path}, mode {item['permissions']})."
                )
            else:
                write_stdout(f"Credentials saved{profile_suffix} to {backend_name} backend.")
        except ConfigurationError as exc:
            print_error(f"Configuration Error: {redact_cli_secrets(str(exc))}")
            sys.exit(1)
        except Exception as exc:
            print_error(f"Error: {redact_cli_secrets(str(exc))}")
            sys.exit(1)


def _cmd_logout(args: argparse.Namespace) -> None:
    """Remove persisted credentials from the active credential store."""
    resolved_format = resolve_output_format(getattr(args, "output_format", None))
    vault_key: str | None = getattr(args, "vault_key", None)
    vault_passphrase: str | None = getattr(args, "vault_passphrase", None)
    all_profiles: bool = bool(getattr(args, "all_profiles", False))

    with ExitStack() as secret_stack:
        secret_stack.enter_context(cli_secret_context(vault_key, vault_passphrase))
        try:
            raw_profile = getattr(args, "profile", None)
            explicit_profile = raw_profile.strip() or None if isinstance(raw_profile, str) else None
            if all_profiles and explicit_profile is not None:
                raise ConfigurationError("Cannot combine --all-profiles with --profile.")

            target_profile: str | None = None
            if not all_profiles:
                target_profile, _ = _resolve_target_profile(args)

            store = _resolve_store_for_command(
                args,
                profile=target_profile,
                for_write=False,
            )
            backend_name = _describe_store_backend(store)

            if all_profiles:
                if isinstance(store, EncryptedFileCredentialStore):
                    store.clear_all()
                elif store is not None:
                    raise ConfigurationError(
                        "--all-profiles is only supported for the encrypted vault backend; "
                        "pass --profile <name> to clear individual OS keyring entries."
                    )
            else:
                store = _clear_credential_store_entry(
                    store,
                    profile=target_profile,
                    secret_stack=secret_stack,
                    non_interactive_error=(
                        "Encrypted vault requires unlock material to clear stored credentials "
                        "in non-interactive sessions. Pass --vault-key/--vault-passphrase, set "
                        f"{VAULT_KEY_ENV}/{VAULT_PASSPHRASE_ENV}, or pass --all-profiles to "
                        "delete the entire vault file."
                    ),
                )

            scope = "all-profiles" if all_profiles else ("profile" if target_profile else "default")
            item: dict[str, Any] = {
                "action": "logout",
                "backend": backend_name,
                "profile": target_profile,
                "all_profiles": all_profiles,
                "scope": scope,
                "cleared": store is not None,
            }
            if isinstance(store, EncryptedFileCredentialStore):
                item["vault_path"] = str(store.path)

            if resolved_format == "json":
                emit_json([item], "auth")
                return

            if store is None:
                write_stdout("No active persistent credential store configured; nothing to clear.")
            elif all_profiles:
                write_stdout(
                    f"Cleared all stored credentials (default and all profiles) from "
                    f"{backend_name} backend."
                )
            else:
                profile_suffix = f" for profile '{target_profile}'" if target_profile else ""
                write_stdout(
                    f"Cleared stored credentials{profile_suffix} from {backend_name} backend."
                )
        except ConfigurationError as exc:
            print_error(f"Configuration Error: {redact_cli_secrets(str(exc))}")
            sys.exit(1)
        except Exception as exc:
            print_error(f"Error: {redact_cli_secrets(str(exc))}")
            sys.exit(1)


def _cmd_status(args: argparse.Namespace) -> None:
    """Report active credential source and backend status without printing secrets."""
    resolved_format = resolve_output_format(getattr(args, "output_format", None))
    backend_arg: str | None = getattr(args, "backend", None)
    vault_path_arg: str | None = getattr(args, "vault_path", None)

    dotenv_values = get_dotenv_context()
    has_env_oidc = _is_env_configured("IMEDNET_OIDC_TOKEN")
    has_env_api = _is_env_configured("IMEDNET_API_KEY")
    has_env_security = _is_env_configured("IMEDNET_SECURITY_KEY")
    env_simulation_raw = os.getenv(SIMULATION_MODE_ENV)
    env_simulation = parse_bool(env_simulation_raw or "false", strict=False)

    has_dotenv_oidc = _is_mapping_configured(dotenv_values, "IMEDNET_OIDC_TOKEN")
    has_dotenv_api = _is_mapping_configured(dotenv_values, "IMEDNET_API_KEY")
    has_dotenv_security = _is_mapping_configured(dotenv_values, "IMEDNET_SECURITY_KEY")
    dotenv_simulation_raw = dotenv_values.get(SIMULATION_MODE_ENV)

    keyring_available = KeyringCredentialStore.is_available()
    vault_available = EncryptedFileCredentialStore.is_available()
    effective_vault_path = (
        EncryptedFileCredentialStore(path=vault_path_arg).path
        if vault_path_arg is not None
        else default_vault_path()
    )

    profile_simulation: bool | None = None
    profile_source: str | None = None
    profile_auth_mode: str | None = None
    profile_has_partial = False
    profile_normalized_mode: NormalizedAuthMode | None = None
    try:
        active_profile_name, selected_profile = _resolve_target_profile(
            args,
            strict_profile=True,
        )
        if selected_profile is not None:
            (
                profile_simulation,
                profile_source,
                profile_auth_mode,
                profile_has_partial,
                profile_normalized_mode,
            ) = _resolve_profile_status_auth(selected_profile)
        store = _resolve_store_for_command(
            args,
            profile=active_profile_name,
            for_write=False,
        )
    except ConfigurationError as exc:
        print_error(f"Configuration Error: {redact_cli_secrets(str(exc))}")
        sys.exit(1)

    backend_name = _describe_store_backend(store)
    store_state = "unconfigured"
    store_auth_mode: str | None = None
    vault_permissions: str | None = None

    if isinstance(store, EncryptedFileCredentialStore):
        if not store.path.exists():
            store_state = "empty"
        else:
            vault_permissions = store.file_mode_octal()
            if not store.has_unlock_material():
                store_state = "locked"
            else:
                try:
                    snapshot = store.get_credentials()
                except Exception:
                    store_state = "error"
                else:
                    if snapshot is None:
                        store_state = "empty"
                    else:
                        store_state = "configured"
                        store_auth_mode = _select_profile_auth_mode(
                            *filter_credentials_for_auth_mode(
                                snapshot.api_key,
                                snapshot.security_key,
                                snapshot.oidc_token,
                                auth_mode=profile_normalized_mode,
                            )
                        )
    elif isinstance(store, KeyringCredentialStore):
        try:
            snapshot = store.get_credentials()
        except Exception:
            store_state = "error"
        else:
            if snapshot is None:
                store_state = "empty"
            else:
                store_state = "configured"
                store_auth_mode = _select_profile_auth_mode(
                    *filter_credentials_for_auth_mode(
                        snapshot.api_key,
                        snapshot.security_key,
                        snapshot.oidc_token,
                        auth_mode=profile_normalized_mode,
                    )
                )

    has_shell_credentials = has_env_oidc or (has_env_api and has_env_security)
    has_store_credentials = store_state == "configured" and store_auth_mode is not None
    allow_dotenv_fallback = active_profile_name is None

    if selected_profile is not None:
        effective_simulation = bool(profile_simulation)
    elif env_simulation_raw is not None:
        effective_simulation = env_simulation
    elif (
        allow_dotenv_fallback
        and not has_shell_credentials
        and not has_store_credentials
        and dotenv_simulation_raw is not None
    ):
        effective_simulation = parse_bool(dotenv_simulation_raw, strict=False)
    else:
        effective_simulation = False

    if effective_simulation:
        active_source = "simulation"
        active_auth_mode = "simulation"
    elif selected_profile is not None:
        if profile_source is not None and profile_auth_mode is not None:
            active_source = profile_source
            active_auth_mode = profile_auth_mode
        elif not profile_has_partial and has_store_credentials and store_auth_mode is not None:
            active_source = backend_name
            active_auth_mode = store_auth_mode
        else:
            active_source = "none"
            active_auth_mode = "unconfigured"
    elif has_env_oidc:
        active_source = "environment"
        active_auth_mode = "oidc"
    elif has_env_api and has_env_security:
        active_source = "environment"
        active_auth_mode = "api-key"
    elif has_store_credentials and store_auth_mode is not None:
        active_source = backend_name
        active_auth_mode = store_auth_mode
    elif allow_dotenv_fallback and has_dotenv_oidc:
        active_source = "dotenv"
        active_auth_mode = "oidc"
    elif allow_dotenv_fallback and has_dotenv_api and has_dotenv_security:
        active_source = "dotenv"
        active_auth_mode = "api-key"
    else:
        active_source = "none"
        active_auth_mode = "unconfigured"

    status_record: dict[str, Any] = {
        "active_source": active_source,
        "auth_mode": active_auth_mode,
        "profile": active_profile_name,
        "active_profile": active_profile_name,
        "backend": backend_name,
        "configured_backend": backend_arg or os.getenv(CREDENTIAL_BACKEND_ENV, "auto"),
        "store_state": store_state,
        "keyring_available": keyring_available,
        "vault_available": vault_available,
        "vault_path": str(effective_vault_path),
        "vault_exists": effective_vault_path.exists(),
        "vault_permissions": vault_permissions,
        "env_api_key_set": has_env_api,
        "env_security_key_set": has_env_security,
        "env_oidc_token_set": has_env_oidc,
        "simulation_mode": effective_simulation,
    }

    if resolved_format == "json":
        emit_json([status_record], "auth")
        return

    lines = [
        f"Active credential source: {active_source} ({active_auth_mode})",
        f"Persistent backend:       {backend_name} ({store_state})",
        f"OS keyring available:     {'yes' if keyring_available else 'no'}",
        f"Encrypted vault ready:    {'yes' if vault_available else 'no'} ({effective_vault_path})",
    ]
    if active_profile_name is not None:
        lines.insert(1, f"Active profile:           {active_profile_name}")
    if vault_permissions is not None:
        lines.append(f"Vault permissions:        {vault_permissions}")
    write_stdout("\n".join(lines))


def setup_parser(subparsers: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Register the ``auth`` command group and its subcommands."""
    parser = subparsers.add_parser("auth", help="Manage stored authentication credentials.")
    sub = parser.add_subparsers(dest="auth_command")

    login_parser = sub.add_parser(
        "login",
        help="Store API keys or an OIDC token in the OS keyring or encrypted local vault.",
    )
    login_parser.add_argument(
        "--backend",
        choices=("auto", "keyring", "vault"),
        default=None,
        help="Credential store backend (default: IMEDNET_CREDENTIAL_BACKEND or auto).",
    )
    login_parser.add_argument(
        "--auth-mode",
        choices=("api-key", "oidc"),
        default=None,
        help=(
            "Authentication mode to store (default: api-key, or oidc if --oidc-token "
            "or --oidc-token-stdin is passed)."
        ),
    )
    login_parser.add_argument(
        "--api-key",
        default=None,
        help="Deprecated: iMednet API key. Prefer --api-key-stdin or IMEDNET_API_KEY.",
    )
    login_parser.add_argument(
        "--api-key-stdin",
        action="store_true",
        default=False,
        help="Read the iMednet API key from standard input.",
    )
    login_parser.add_argument(
        "--security-key",
        default=None,
        help=(
            "Deprecated: iMednet security key. Prefer --security-key-stdin or IMEDNET_SECURITY_KEY."
        ),
    )
    login_parser.add_argument(
        "--security-key-stdin",
        action="store_true",
        default=False,
        help="Read the iMednet security key from standard input.",
    )
    login_parser.add_argument(
        "--oidc-token",
        default=None,
        help="Deprecated: OIDC bearer token. Prefer --oidc-token-stdin or IMEDNET_OIDC_TOKEN.",
    )
    login_parser.add_argument(
        "--oidc-token-stdin",
        action="store_true",
        default=False,
        help="Read the OIDC bearer token from standard input.",
    )
    login_parser.add_argument(
        "--vault-path",
        default=None,
        help="Override path for the encrypted local credential vault.",
    )
    login_parser.add_argument(
        "--vault-key",
        default=None,
        help=(
            "Deprecated: Fernet key for encrypting the local vault. "
            f"Prefer --vault-key-stdin or {VAULT_KEY_ENV}."
        ),
    )
    login_parser.add_argument(
        "--vault-key-stdin",
        action="store_true",
        default=False,
        help="Read the local vault Fernet key from standard input.",
    )
    login_parser.add_argument(
        "--vault-passphrase",
        default=None,
        help=(
            "Deprecated: Passphrase for encrypting the local vault. "
            f"Prefer --vault-passphrase-stdin or {VAULT_PASSPHRASE_ENV}."
        ),
    )
    login_parser.add_argument(
        "--vault-passphrase-stdin",
        action="store_true",
        default=False,
        help="Read the local vault passphrase from standard input.",
    )
    add_output_format(login_parser)
    login_parser.set_defaults(func=_cmd_login)

    logout_parser = sub.add_parser(
        "logout",
        help="Remove stored credentials from the OS keyring or encrypted local vault.",
    )
    _add_credential_store_clear_args(logout_parser)
    logout_parser.add_argument(
        "--all-profiles",
        action="store_true",
        default=False,
        help=(
            "Delete the entire encrypted vault file (default slot and all named profiles) "
            "without decryption."
        ),
    )
    add_output_format(logout_parser)
    logout_parser.set_defaults(func=_cmd_logout)

    status_parser = sub.add_parser(
        "status",
        help="Show active credential source and backend status without printing secrets.",
    )
    status_parser.add_argument(
        "--backend",
        choices=("auto", "keyring", "vault"),
        default=None,
        help="Credential store backend to inspect (default: IMEDNET_CREDENTIAL_BACKEND or auto).",
    )
    status_parser.add_argument(
        "--vault-path",
        default=None,
        help="Override path for the encrypted local credential vault.",
    )
    add_output_format(status_parser)
    status_parser.set_defaults(func=_cmd_status)
