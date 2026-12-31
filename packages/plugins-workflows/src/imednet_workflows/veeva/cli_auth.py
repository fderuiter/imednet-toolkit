"""CLI commands for ``imednet veeva auth`` (login, status, logout)."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from imednet.errors import ConfigurationError
from imednet.spi.cli import (
    add_no_interactive,
    add_output_format,
    cli_secret_context,
    emit_json,
    is_non_interactive,
    print_error,
    redact_cli_secrets,
    resolve_output_format,
    supports_interactive_stdin,
    write_stdout,
)

from .._store_paths import resolve_effective_profile
from ..wizard import prompt_input
from .client import ACCESS_TOKEN_ENV, PASSWORD_ENV, USERNAME_ENV, VeevaCredentials, validate_host
from .config import load_config, resolve_config_path
from .stores import (
    CREDENTIAL_BACKEND_ENV,
    VAULT_KEY_ENV,
    VAULT_PASSPHRASE_ENV,
    EncryptedFileVeevaCredentialStore,
    KeyringVeevaCredentialStore,
    VeevaCredentialScope,
    VeevaStoreOptions,
    default_veeva_vault_path,
    inspect_veeva_credential_store,
    resolve_veeva_credential_store,
)


@dataclass(frozen=True, slots=True)
class _SecretArgSpec:
    flag_attr: str
    flag_name: str
    stdin_attr: str
    stdin_flag: str
    label: str
    hint_env: str | None = None


_VAULT_KEY_SPEC = _SecretArgSpec(
    flag_attr="vault_key",
    flag_name="--vault-key",
    stdin_attr="vault_key_stdin",
    stdin_flag="--vault-key-stdin",
    label="vault key",
    hint_env=VAULT_KEY_ENV,
)
_VAULT_PASSPHRASE_SPEC = _SecretArgSpec(
    flag_attr="vault_passphrase",
    flag_name="--vault-passphrase",
    stdin_attr="vault_passphrase_stdin",
    stdin_flag="--vault-passphrase-stdin",
    label="vault passphrase",
    hint_env=VAULT_PASSPHRASE_ENV,
)
_ACCESS_TOKEN_SPEC = _SecretArgSpec(
    flag_attr="access_token",
    flag_name="--access-token",
    stdin_attr="access_token_stdin",
    stdin_flag="--access-token-stdin",
    label="Vault access token",
    hint_env=ACCESS_TOKEN_ENV,
)
_PASSWORD_SPEC = _SecretArgSpec(
    flag_attr="password",
    flag_name="--password",
    stdin_attr="password_stdin",
    stdin_flag="--password-stdin",
    label="Vault password",
    hint_env=PASSWORD_ENV,
)


def _can_prompt(args: argparse.Namespace) -> bool:
    return (
        not getattr(args, "no_interactive", False)
        and not is_non_interactive()
        and supports_interactive_stdin()
    )


def _prompt_hidden(args: argparse.Namespace, prompt: str) -> str:
    if not _can_prompt(args):
        raise ConfigurationError(
            "Interactive TTY required to prompt for secrets; pass --*-stdin or set "
            "environment variables in non-interactive sessions."
        )
    return getpass.getpass(prompt)


def _read_secret_arg(args: argparse.Namespace, spec: _SecretArgSpec) -> str | None:
    raw_flag: str | None = getattr(args, spec.flag_attr, None)
    use_stdin = bool(getattr(args, spec.stdin_attr, False))
    if raw_flag is not None and use_stdin:
        raise ConfigurationError(f"Cannot combine {spec.flag_name} with {spec.stdin_flag}.")
    if raw_flag is not None:
        alt = f"{spec.stdin_flag} or {spec.hint_env}" if spec.hint_env else spec.stdin_flag
        print_error(
            f"Warning: Passing {spec.label} via {spec.flag_name} exposes secrets in process "
            f"listings; use {alt} instead."
        )
        return raw_flag
    if use_stdin:
        value = sys.stdin.read().rstrip("\r\n")
        if not value.strip():
            raise ConfigurationError(f"No {spec.label} provided on stdin for {spec.stdin_flag}.")
        return value
    return None


def _read_vault_unlock_options(
    args: argparse.Namespace, secret_stack: ExitStack
) -> VeevaStoreOptions:
    vault_key = _read_secret_arg(args, _VAULT_KEY_SPEC)
    vault_passphrase = _read_secret_arg(args, _VAULT_PASSPHRASE_SPEC)
    secret_stack.enter_context(cli_secret_context(vault_key, vault_passphrase))
    return VeevaStoreOptions(
        backend=getattr(args, "backend", None),
        vault_path=getattr(args, "vault_path", None),
        vault_key=vault_key,
        vault_passphrase=vault_passphrase,
    )


def _validate_single_stdin(args: argparse.Namespace, pairs: tuple[tuple[str, str], ...]) -> None:
    enabled = [flag for attr, flag in pairs if bool(getattr(args, attr, False))]
    if len(enabled) > 1:
        raise ConfigurationError(
            f"Cannot combine multiple stdin secret flags ({', '.join(enabled)}); "
            "standard input provides only one stream."
        )


def _resolve_profile(args: argparse.Namespace) -> str | None:
    raw_profile = getattr(args, "profile", None)
    explicit = raw_profile.strip() or None if isinstance(raw_profile, str) else None
    return resolve_effective_profile(explicit)


def _resolve_target_vault(
    args: argparse.Namespace, *, allow_prompt: bool, required: bool
) -> tuple[str, int] | None:
    """Resolve ``(normalized_host, vault_id)`` from flags, Study mapping, or prompt."""
    raw_dns = getattr(args, "vault_dns", None)
    raw_id = getattr(args, "vault_id", None)
    if bool(raw_dns) != bool(raw_id):
        raise ConfigurationError("Pass --vault-dns and --vault-id together.")
    if raw_dns and raw_id is not None:
        host = validate_host(str(raw_dns))
        text_id = str(raw_id).strip()
        if not text_id.isdigit() or int(text_id) <= 0:
            raise ConfigurationError("The Vault ID must be a positive number.")
        return host, int(text_id)

    config_arg = getattr(args, "config", None)
    study_arg = getattr(args, "study", None)
    if config_arg or study_arg:
        path = Path(config_arg).expanduser() if config_arg else resolve_config_path(str(study_arg))
        cfg = load_config(path)
        return cfg.vault_dns, cfg.vault_id

    if allow_prompt and _can_prompt(args):
        host = validate_host(
            prompt_input("Vault DNS (mycompany-ctms.veevavault.com)", allow_clear=False).strip()
        )
        raw_vault_id = prompt_input("Vault ID (number)", allow_clear=False).strip()
        if not raw_vault_id.isdigit() or int(raw_vault_id) <= 0:
            raise ConfigurationError("The Vault ID must be a positive number.")
        return host, int(raw_vault_id)

    if required:
        raise ConfigurationError("Specify --vault-dns and --vault-id, or pass --study / --config.")
    return None


def _unlock_vault_if_needed(
    store: Any,
    args: argparse.Namespace,
    *,
    scope: VeevaCredentialScope | None,
    secret_stack: ExitStack,
    confirm_new: bool,
) -> Any:
    if not isinstance(store, EncryptedFileVeevaCredentialStore) or store.has_unlock_material():
        return store
    if not _can_prompt(args):
        raise ConfigurationError(
            "Encrypted Veeva vault requires a key or passphrase in non-interactive sessions. "
            "Pass --vault-key-stdin or --vault-passphrase-stdin, or set "
            f"{VAULT_KEY_ENV} or {VAULT_PASSPHRASE_ENV}."
        )
    is_new = not store.path.exists()
    passphrase = _prompt_hidden(args, "Vault passphrase: ")
    secret_stack.enter_context(cli_secret_context(passphrase))
    if not passphrase:
        raise ConfigurationError("Vault passphrase cannot be empty.")
    if confirm_new and is_new:
        confirm = _prompt_hidden(args, "Confirm vault passphrase: ")
        secret_stack.enter_context(cli_secret_context(confirm))
        if passphrase != confirm:
            raise ConfigurationError("Vault passphrases do not match.")
    return EncryptedFileVeevaCredentialStore(scope, path=store.path, passphrase=passphrase)


def _infer_auth_mode(args: argparse.Namespace) -> str:
    explicit: str | None = getattr(args, "auth_mode", None)
    if explicit is not None:
        return explicit
    if getattr(args, "access_token", None) is not None or bool(
        getattr(args, "access_token_stdin", False)
    ):
        return "access-token"
    if (
        getattr(args, "username", None) is not None
        or getattr(args, "password", None) is not None
        or bool(getattr(args, "password_stdin", False))
    ):
        return "password"
    if os.environ.get(ACCESS_TOKEN_ENV, "").strip() and not (
        os.environ.get(USERNAME_ENV, "").strip() or os.environ.get(PASSWORD_ENV, "")
    ):
        return "access-token"
    return "password"


def _require_target_vault(args: argparse.Namespace, *, allow_prompt: bool) -> tuple[str, int]:
    target = _resolve_target_vault(args, allow_prompt=allow_prompt, required=True)
    if target is None:
        raise ConfigurationError("Specify --vault-dns and --vault-id, or pass --study / --config.")
    return target


def _collect_token_credentials(args: argparse.Namespace) -> VeevaCredentials:
    token = _read_secret_arg(args, _ACCESS_TOKEN_SPEC)
    if token is None:
        token = os.environ.get(ACCESS_TOKEN_ENV, "").strip() or None
    if token is None:
        token = _prompt_hidden(args, "Vault access token (hidden): ").strip()
    if not token:
        raise ConfigurationError("Vault access token cannot be empty.")
    return VeevaCredentials(access_token=token)


def _collect_password_credentials(args: argparse.Namespace) -> VeevaCredentials:
    username = getattr(args, "username", None) or os.environ.get(USERNAME_ENV, "").strip() or None
    if not username:
        if not _can_prompt(args):
            raise ConfigurationError("Pass --username when interactive prompts are unavailable.")
        username = prompt_input("Vault user name", allow_clear=False).strip()
    password = _read_secret_arg(args, _PASSWORD_SPEC)
    if password is None:
        password = os.environ.get(PASSWORD_ENV, "") or None
    if password is None:
        password = _prompt_hidden(args, "Vault password (hidden): ")
    if not username or not password:
        raise ConfigurationError("Both Vault user name and password are required.")
    return VeevaCredentials(username=username, password=password)


def _emit_login_result(
    store: Any,
    scope: VeevaCredentialScope,
    creds: VeevaCredentials,
    *,
    resolved_format: str,
) -> None:
    item: dict[str, Any] = {
        "action": "login",
        "backend": store.backend_name,
        "auth_mode": creds.auth_mode,
        "profile": scope.profile,
        "vault_dns": scope.host,
        "vault_id": scope.vault_id,
        "stored": True,
    }
    if isinstance(store, EncryptedFileVeevaCredentialStore):
        item["vault_path"] = str(store.path)
        item["permissions"] = store.file_mode_octal()

    if resolved_format == "json":
        emit_json([item], "veeva_auth")
        return

    profile_label = f" for profile '{scope.profile}'" if scope.profile else ""
    target_label = f"({scope.host}, Vault {scope.vault_id})"
    if isinstance(store, EncryptedFileVeevaCredentialStore):
        write_stdout(
            f"Veeva credentials saved{profile_label} {target_label} "
            f"to encrypted vault ({store.path}, mode {item['permissions']})."
        )
    else:
        write_stdout(
            f"Veeva credentials saved{profile_label} {target_label} "
            f"to {store.backend_name} backend."
        )


def _cmd_login(args: argparse.Namespace) -> None:
    """Save profile- and Vault-scoped Veeva credentials to the persistent store."""
    resolved_format = resolve_output_format(getattr(args, "output_format", None))
    with ExitStack() as secret_stack:
        secret_stack.enter_context(
            cli_secret_context(
                getattr(args, "password", None),
                getattr(args, "access_token", None),
                getattr(args, "vault_key", None),
                getattr(args, "vault_passphrase", None),
            )
        )
        try:
            _validate_single_stdin(
                args,
                (
                    ("password_stdin", "--password-stdin"),
                    ("access_token_stdin", "--access-token-stdin"),
                    ("vault_key_stdin", "--vault-key-stdin"),
                    ("vault_passphrase_stdin", "--vault-passphrase-stdin"),
                ),
            )
            store_options = _read_vault_unlock_options(args, secret_stack)
            profile = _resolve_profile(args)
            host, vault_id = _require_target_vault(args, allow_prompt=True)
            scope = VeevaCredentialScope(profile=profile, host=host, vault_id=vault_id)

            store = resolve_veeva_credential_store(scope, options=store_options, for_write=True)
            if store is None:
                raise ConfigurationError(
                    "No persistent Veeva credential backend is available. Install "
                    "'imednet[keyring]' for OS keyring support or 'imednet[crypto]' "
                    "for encrypted vault fallback."
                )

            creds = (
                _collect_token_credentials(args)
                if _infer_auth_mode(args) == "access-token"
                else _collect_password_credentials(args)
            )
            secret_stack.enter_context(cli_secret_context(*creds.secret_values()))
            store = _unlock_vault_if_needed(
                store, args, scope=scope, secret_stack=secret_stack, confirm_new=True
            )
            store.set_credentials(creds)
            _emit_login_result(store, scope, creds, resolved_format=resolved_format)
        except ConfigurationError as exc:
            print_error(f"Configuration Error: {redact_cli_secrets(str(exc))}")
            sys.exit(1)
        except Exception as exc:
            print_error(f"Error: {redact_cli_secrets(str(exc))}")
            sys.exit(1)


def _cmd_status(args: argparse.Namespace) -> None:
    """Inspect Veeva credential store status without prompting or exposing secrets."""
    resolved_format = resolve_output_format(getattr(args, "output_format", None))
    backend_arg: str | None = getattr(args, "backend", None)
    vault_path_arg: str | None = getattr(args, "vault_path", None)

    has_env_token = bool(os.environ.get(ACCESS_TOKEN_ENV, "").strip())
    has_env_user = bool(os.environ.get(USERNAME_ENV, "").strip())
    has_env_pass = bool(os.environ.get(PASSWORD_ENV, ""))
    has_env_creds = has_env_token or (has_env_user and has_env_pass)
    env_auth_mode = "access-token" if has_env_token else ("password" if has_env_creds else None)

    keyring_available = KeyringVeevaCredentialStore.is_available()
    vault_available = EncryptedFileVeevaCredentialStore.is_available()
    effective_vault_path = (
        Path(vault_path_arg).expanduser() if vault_path_arg else default_veeva_vault_path()
    )

    try:
        profile = _resolve_profile(args)
        target = _resolve_target_vault(args, allow_prompt=False, required=False)
        scope = (
            VeevaCredentialScope(profile=profile, host=target[0], vault_id=target[1])
            if target is not None
            else None
        )
        store_options = VeevaStoreOptions(
            backend=backend_arg,
            vault_path=vault_path_arg,
            vault_key=getattr(args, "vault_key", None),
            vault_passphrase=getattr(args, "vault_passphrase", None),
        )
        store_status = inspect_veeva_credential_store(
            scope,
            options=store_options,
            raise_on_config_error=True,
        )
    except ConfigurationError as exc:
        print_error(f"Configuration Error: {redact_cli_secrets(str(exc))}")
        sys.exit(1)

    if store_status.state == "configured" and store_status.auth_mode is not None:
        active_source = store_status.backend
        active_auth_mode = store_status.auth_mode
    elif has_env_creds and env_auth_mode is not None:
        active_source = "environment"
        active_auth_mode = env_auth_mode
    else:
        active_source = "none"
        active_auth_mode = "unconfigured"

    record: dict[str, Any] = {
        "active_source": active_source,
        "auth_mode": active_auth_mode,
        "profile": profile,
        "vault_dns": scope.host if scope is not None else None,
        "vault_id": scope.vault_id if scope is not None else None,
        "backend": store_status.backend,
        "configured_backend": backend_arg or os.getenv(CREDENTIAL_BACKEND_ENV, "auto"),
        "store_state": store_status.state,
        "keyring_available": keyring_available,
        "vault_available": vault_available,
        "vault_path": str(effective_vault_path),
        "vault_exists": effective_vault_path.exists(),
        "vault_permissions": store_status.vault_permissions,
        "entry_count": store_status.entry_count,
        "env_access_token_set": has_env_token,
        "env_username_set": has_env_user,
        "env_password_set": has_env_pass,
    }

    if resolved_format == "json":
        emit_json([record], "veeva_auth")
        return

    lines = [f"Active Veeva credential source: {active_source} ({active_auth_mode})"]
    if profile is not None:
        lines.append(f"Active profile:                 {profile}")
    if scope is not None:
        lines.append(f"Target Vault:                   {scope.host} (ID {scope.vault_id})")
    vault_ready = "yes" if vault_available else "no"
    lines.extend(
        [
            f"Persistent backend:             {store_status.backend} ({store_status.state})",
            f"OS keyring available:           {'yes' if keyring_available else 'no'}",
            f"Encrypted vault ready:          {vault_ready} ({effective_vault_path})",
        ]
    )
    if store_status.vault_permissions is not None:
        lines.append(f"Vault permissions:              {store_status.vault_permissions}")
    if store_status.entry_count is not None:
        lines.append(f"Stored Vault entries:           {store_status.entry_count}")
    write_stdout("\n".join(lines))


def _emit_logout_result(
    store: Any,
    scope: VeevaCredentialScope | None,
    *,
    profile: str | None,
    clear_all: bool,
    resolved_format: str,
) -> None:
    backend_name = store.backend_name if store is not None else "none"
    item: dict[str, Any] = {
        "action": "logout",
        "backend": backend_name,
        "profile": profile,
        "vault_dns": scope.host if scope is not None else None,
        "vault_id": scope.vault_id if scope is not None else None,
        "all": clear_all,
        "cleared": store is not None,
    }
    if isinstance(store, EncryptedFileVeevaCredentialStore):
        item["vault_path"] = str(store.path)

    if resolved_format == "json":
        emit_json([item], "veeva_auth")
        return

    if store is None:
        write_stdout("No active Veeva credential store configured; nothing to clear.")
    elif clear_all or scope is None:
        write_stdout(f"Cleared all stored Veeva credentials from {backend_name} backend.")
    else:
        profile_label = f" for profile '{profile}'" if profile else ""
        write_stdout(
            f"Cleared stored Veeva credentials{profile_label} "
            f"({scope.host}, Vault {scope.vault_id}) from {backend_name} backend."
        )


def _cmd_logout(args: argparse.Namespace) -> None:
    """Delete stored profile- and Vault-scoped Veeva credentials."""
    resolved_format = resolve_output_format(getattr(args, "output_format", None))
    clear_all = bool(getattr(args, "all", False))
    with ExitStack() as secret_stack:
        secret_stack.enter_context(
            cli_secret_context(
                getattr(args, "vault_key", None),
                getattr(args, "vault_passphrase", None),
            )
        )
        try:
            _validate_single_stdin(
                args,
                (
                    ("vault_key_stdin", "--vault-key-stdin"),
                    ("vault_passphrase_stdin", "--vault-passphrase-stdin"),
                ),
            )
            store_options = _read_vault_unlock_options(args, secret_stack)
            profile = _resolve_profile(args)
            scope: VeevaCredentialScope | None = None
            if not clear_all:
                host, vault_id = _require_target_vault(args, allow_prompt=True)
                scope = VeevaCredentialScope(profile=profile, host=host, vault_id=vault_id)

            store = resolve_veeva_credential_store(scope, options=store_options, for_write=False)
            if clear_all:
                if isinstance(store, EncryptedFileVeevaCredentialStore):
                    store.clear_all()
                elif store is not None:
                    raise ConfigurationError(
                        "--all is only supported for the encrypted vault backend; "
                        "pass --vault-dns and --vault-id (or --study) to clear OS keyring entries."
                    )
            elif store is not None:
                store = _unlock_vault_if_needed(
                    store, args, scope=scope, secret_stack=secret_stack, confirm_new=False
                )
                store.clear()

            _emit_logout_result(
                store,
                scope,
                profile=profile,
                clear_all=clear_all,
                resolved_format=resolved_format,
            )
        except ConfigurationError as exc:
            print_error(f"Configuration Error: {redact_cli_secrets(str(exc))}")
            sys.exit(1)
        except Exception as exc:
            print_error(f"Error: {redact_cli_secrets(str(exc))}")
            sys.exit(1)


def _add_vault_target_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--study", default=None, help="Study key whose mapping defines the Vault.")
    parser.add_argument("--config", metavar="FILE", help="Mapping file to read Vault target from.")
    parser.add_argument(
        "--vault-dns", default=None, help="Vault host name, such as mycompany-ctms.veevavault.com."
    )
    parser.add_argument("--vault-id", default=None, help="Numeric Vault ID.")


def _add_store_args(parser: argparse.ArgumentParser, *, include_unlock: bool) -> None:
    parser.add_argument(
        "--backend",
        choices=("auto", "keyring", "vault"),
        default=None,
        help="Credential store backend (default: IMEDNET_CREDENTIAL_BACKEND or auto).",
    )
    parser.add_argument(
        "--vault-path",
        default=None,
        help="Override path for the encrypted local Veeva credential vault.",
    )
    if include_unlock:
        parser.add_argument(
            "--vault-key",
            default=None,
            help=(
                "Deprecated: Fernet key for the local vault. "
                f"Prefer --vault-key-stdin or {VAULT_KEY_ENV}."
            ),
        )
        parser.add_argument(
            "--vault-key-stdin",
            action="store_true",
            default=False,
            help="Read the local vault Fernet key from standard input.",
        )
        parser.add_argument(
            "--vault-passphrase",
            default=None,
            help=(
                "Deprecated: Passphrase for the local vault. "
                f"Prefer --vault-passphrase-stdin or {VAULT_PASSPHRASE_ENV}."
            ),
        )
        parser.add_argument(
            "--vault-passphrase-stdin",
            action="store_true",
            default=False,
            help="Read the local vault passphrase from standard input.",
        )


def setup_auth_parser(subparsers: argparse._SubParsersAction[Any]) -> None:
    """Register ``imednet veeva auth`` and its ``login``, ``status``, and ``logout`` commands."""
    auth_parser = subparsers.add_parser(
        "auth",
        help="Manage profile-scoped Veeva Vault credentials.",
        description="Save, inspect, and clear profile-scoped Veeva Vault credentials.",
    )
    sub = auth_parser.add_subparsers(dest="veeva_auth_command", metavar="ACTION", required=True)

    login = sub.add_parser(
        "login", help="Save Vault credentials for the active profile and target Vault."
    )
    _add_vault_target_args(login)
    login.add_argument(
        "--auth-mode",
        choices=("password", "access-token"),
        default=None,
        help=(
            "Vault authentication mode to store "
            "(default: password, or access-token when token flags are used)."
        ),
    )
    login.add_argument("--username", default=None, help="Vault user name.")
    login.add_argument(
        "--password",
        default=None,
        help=f"Deprecated: Vault password. Prefer --password-stdin or {PASSWORD_ENV}.",
    )
    login.add_argument(
        "--password-stdin",
        action="store_true",
        default=False,
        help="Read the Vault password from standard input.",
    )
    login.add_argument(
        "--access-token",
        default=None,
        help=f"Deprecated: Vault access token. Prefer --access-token-stdin or {ACCESS_TOKEN_ENV}.",
    )
    login.add_argument(
        "--access-token-stdin",
        action="store_true",
        default=False,
        help="Read the Vault access token from standard input.",
    )
    _add_store_args(login, include_unlock=True)
    add_output_format(login)
    add_no_interactive(login)
    login.set_defaults(func=_cmd_login)

    status = sub.add_parser(
        "status", help="Inspect Veeva credential store status without exposing secrets."
    )
    _add_vault_target_args(status)
    _add_store_args(status, include_unlock=False)
    add_output_format(status)
    status.set_defaults(func=_cmd_status)

    logout = sub.add_parser(
        "logout", help="Delete stored Vault credentials for the active profile and target Vault."
    )
    _add_vault_target_args(logout)
    logout.add_argument(
        "--all",
        action="store_true",
        default=False,
        help="Delete the entire encrypted Veeva credential vault file without decryption.",
    )
    _add_store_args(logout, include_unlock=True)
    add_output_format(logout)
    add_no_interactive(logout)
    logout.set_defaults(func=_cmd_logout)
