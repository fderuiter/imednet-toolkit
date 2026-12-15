"""CLI commands for managing persistent authentication credentials."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

from imednet.auth.credentials import Credentials, CredentialStore
from imednet.auth.stores import (
    CREDENTIAL_BACKEND_ENV,
    VAULT_KEY_ENV,
    EncryptedFileCredentialStore,
    KeyringCredentialStore,
    default_vault_path,
    resolve_credential_store,
)
from imednet.errors.validation import ConfigurationError

from ..decorators import cli_secret_context, redact_cli_secrets
from ..utils.args import add_output_format, resolve_output_format
from ..utils.output import print_error
from ..utils.terminal import supports_interactive_stdin


def _prompt_secret(prompt: str) -> str:
    """Prompt for a masked secret value on an interactive TTY."""
    return getpass.getpass(prompt).strip()


def _prompt_choice(prompt: str, *, default: str) -> str:
    """Prompt for a short non-secret choice with a default value."""
    raw = input(prompt).strip().lower()
    return raw or default


def _resolve_login_vault_key(
    *,
    store: EncryptedFileCredentialStore,
    interactive: bool,
) -> str:
    """Obtain an unlock key or passphrase for the encrypted vault without hanging."""
    env_key = os.environ.get(VAULT_KEY_ENV, "").strip()
    if env_key:
        return env_key
    if not interactive:
        print_error(
            f"Error: Encrypted vault backend requires {VAULT_KEY_ENV} in non-interactive mode."
        )
        sys.exit(1)
    first = _prompt_secret("Vault passphrase (used to encrypt local credentials): ")
    if not first:
        print_error("Error: Vault passphrase cannot be empty.")
        sys.exit(1)
    if not store.exists():
        confirm = _prompt_secret("Confirm vault passphrase: ")
        if confirm != first:
            print_error("Error: Vault passphrases do not match.")
            sys.exit(1)
    return first


def _collect_login_credentials(
    *,
    auth_mode: str | None,
    from_env: bool,
    interactive: bool,
) -> tuple[Credentials, str]:
    """Collect credentials either from environment variables or masked interactive prompts."""
    if from_env:
        env_oidc = os.environ.get("IMEDNET_OIDC_TOKEN", "").strip()
        env_api = os.environ.get("IMEDNET_API_KEY", "").strip()
        env_sec = os.environ.get("IMEDNET_SECURITY_KEY", "").strip()

        resolved_mode = auth_mode
        if resolved_mode is None:
            resolved_mode = "oidc" if env_oidc else "api-key"

        if resolved_mode == "oidc":
            if not env_oidc:
                print_error(
                    "Error: IMEDNET_OIDC_TOKEN must be set when using --from-env with oidc."
                )
                sys.exit(1)
            return Credentials(oidc_token=env_oidc), "oidc"

        if not env_api or not env_sec:
            print_error(
                "Error: IMEDNET_API_KEY and IMEDNET_SECURITY_KEY must be set when using --from-env."
            )
            sys.exit(1)
        return Credentials(api_key=env_api, security_key=env_sec), "api-key"

    if not interactive:
        print_error(
            "Error: Interactive TTY required for `imednet auth login`. "
            "Pass `--from-env` (with IMEDNET_API_KEY/IMEDNET_SECURITY_KEY or IMEDNET_OIDC_TOKEN) "
            "in non-interactive sessions."
        )
        sys.exit(1)

    resolved_mode = auth_mode
    if resolved_mode is None:
        choice = _prompt_choice(
            "Authentication mode ([1] API Key & Security Key, [2] OIDC Token) [1]: ",
            default="1",
        )
        resolved_mode = "oidc" if choice in {"2", "oidc"} else "api-key"

    if resolved_mode == "oidc":
        oidc_token = _prompt_secret("IMEDNET_OIDC_TOKEN: ")
        if not oidc_token:
            print_error("Error: OIDC token cannot be empty.")
            sys.exit(1)
        return Credentials(oidc_token=oidc_token), "oidc"

    api_key = _prompt_secret("IMEDNET_API_KEY: ")
    security_key = _prompt_secret("IMEDNET_SECURITY_KEY: ")
    if not api_key or not security_key:
        print_error("Error: Both API key and security key are required.")
        sys.exit(1)
    return Credentials(api_key=api_key, security_key=security_key), "api-key"


def _handle_login(args: argparse.Namespace) -> None:
    """Persist iMednet credentials into the OS keyring or encrypted local vault."""
    interactive = supports_interactive_stdin()
    backend_arg: str | None = getattr(args, "backend", None)
    vault_path_arg: str | None = getattr(args, "vault_path", None)
    auth_mode_arg: str | None = getattr(args, "auth_mode", None)
    from_env = bool(getattr(args, "from_env", False))

    try:
        store = resolve_credential_store(
            backend=backend_arg,
            vault_path=vault_path_arg,
            create_if_missing=True,
        )
    except ConfigurationError as exc:
        print_error(f"Error: {redact_cli_secrets(str(exc))}")
        sys.exit(1)

    if store is None:
        print_error(
            "Error: No persistent credential store backend is available. "
            "Install `imednet[keyring]` or `imednet[crypto]`."
        )
        sys.exit(1)

    vault_key: str | None = None
    if isinstance(store, EncryptedFileCredentialStore):
        vault_key = _resolve_login_vault_key(store=store, interactive=interactive)
        store = EncryptedFileCredentialStore(path=store.path, vault_key=vault_key)

    creds, resolved_mode = _collect_login_credentials(
        auth_mode=auth_mode_arg,
        from_env=from_env,
        interactive=interactive,
    )

    with cli_secret_context(creds.api_key, creds.security_key, creds.oidc_token, vault_key):
        try:
            store.set_credentials(creds)
        except Exception as exc:
            print_error(f"Error storing credentials: {redact_cli_secrets(str(exc))}")
            sys.exit(1)

    backend_name = getattr(store, "backend_name", type(store).__name__)
    if isinstance(store, EncryptedFileCredentialStore):
        print(
            f"Credentials ({resolved_mode}) stored in encrypted vault at {store.path} "
            "(permissions 0600)."
        )
    else:
        print(f"Credentials ({resolved_mode}) stored in {backend_name} backend.")


def _handle_logout(args: argparse.Namespace) -> None:
    """Clear stored credentials from the active or selected persistent backend."""
    backend_arg: str = getattr(args, "backend", "auto") or "auto"
    vault_path_arg: str | None = getattr(args, "vault_path", None)

    cleared: list[str] = []
    if backend_arg == "all":
        if KeyringCredentialStore.is_available():
            try:
                KeyringCredentialStore().clear()
                cleared.append("keyring")
            except Exception as exc:
                print_error(f"Error clearing keyring credentials: {redact_cli_secrets(str(exc))}")
                sys.exit(1)
        vault_store = EncryptedFileCredentialStore(path=vault_path_arg)
        if vault_store.exists():
            vault_store.clear()
            cleared.append("vault")
        if cleared:
            print(f"Cleared stored credentials from: {', '.join(cleared)}.")
        else:
            print("No stored credentials found.")
        return

    try:
        store = resolve_credential_store(
            backend=backend_arg,
            vault_path=vault_path_arg,
            create_if_missing=False,
        )
    except ConfigurationError as exc:
        print_error(f"Error: {redact_cli_secrets(str(exc))}")
        sys.exit(1)

    if store is None:
        print("No stored credentials found.")
        return

    try:
        store.clear()
    except Exception as exc:
        print_error(f"Error clearing credentials: {redact_cli_secrets(str(exc))}")
        sys.exit(1)

    backend_name = getattr(store, "backend_name", type(store).__name__)
    print(f"Cleared stored credentials from {backend_name} backend.")


def _inspect_store_state(store: CredentialStore | None) -> tuple[str, str]:
    """Return ``(stored_state, auth_mode)`` without exposing any secret values."""
    if store is None:
        return "none", "none"
    if isinstance(store, EncryptedFileCredentialStore):
        if not store.exists():
            return "empty", "none"
        if not os.environ.get(VAULT_KEY_ENV, "").strip():
            return "locked", "unknown"
    try:
        creds = store.get_credentials()
    except Exception:
        return "locked", "unknown"
    if creds is None:
        return "empty", "none"
    if creds.oidc_token:
        return "stored", "oidc"
    if creds.api_key and creds.security_key:
        return "stored", "api-key"
    return "partial", "partial"


def _format_file_mode(path: Path) -> str | None:
    """Return octal permission string (e.g. ``'0600'``) if *path* exists on POSIX."""
    if not path.is_file() or os.name != "posix":
        return None
    return f"{stat.S_IMODE(path.stat().st_mode):04o}"


def _handle_status(args: argparse.Namespace) -> None:
    """Display active credential store backend and authentication status without secrets."""
    backend_arg: str | None = getattr(args, "backend", None)
    vault_path_arg: str | None = getattr(args, "vault_path", None)
    output_format = resolve_output_format(getattr(args, "output_format", None), allow_csv=False)

    keyring_available = KeyringCredentialStore.is_available()
    crypto_available = EncryptedFileCredentialStore.is_available()
    vault_path = Path(vault_path_arg).expanduser() if vault_path_arg else default_vault_path()
    vault_exists = vault_path.is_file()
    vault_mode = _format_file_mode(vault_path)

    configured_backend = (
        backend_arg
        if backend_arg is not None
        else (os.environ.get(CREDENTIAL_BACKEND_ENV, "auto").strip() or "auto")
    )

    active_store: CredentialStore | None = None
    backend_error: str | None = None
    try:
        active_store = resolve_credential_store(
            backend=backend_arg,
            vault_path=vault_path_arg,
            create_if_missing=False,
        )
    except ConfigurationError as exc:
        backend_error = redact_cli_secrets(str(exc))

    active_backend = (
        getattr(active_store, "backend_name", type(active_store).__name__)
        if active_store is not None
        else "none"
    )
    stored_state, stored_auth_mode = _inspect_store_state(active_store)

    env_oidc = bool(os.environ.get("IMEDNET_OIDC_TOKEN", "").strip())
    env_api = bool(os.environ.get("IMEDNET_API_KEY", "").strip())
    env_sec = bool(os.environ.get("IMEDNET_SECURITY_KEY", "").strip())
    env_configured = env_oidc or (env_api and env_sec)

    status_payload: dict[str, Any] = {
        "configuredBackend": configured_backend,
        "activeBackend": active_backend,
        "keyringAvailable": keyring_available,
        "vaultAvailable": crypto_available,
        "vaultPath": str(vault_path),
        "vaultExists": vault_exists,
        "vaultPermissions": vault_mode,
        "storedState": stored_state,
        "storedAuthMode": stored_auth_mode,
        "environmentOverridesActive": env_configured,
        "environmentVariablesPresent": {
            "IMEDNET_API_KEY": env_api,
            "IMEDNET_SECURITY_KEY": env_sec,
            "IMEDNET_OIDC_TOKEN": env_oidc,
            "IMEDNET_VAULT_KEY": bool(os.environ.get(VAULT_KEY_ENV, "").strip()),
        },
    }
    if backend_error is not None:
        status_payload["error"] = backend_error

    if output_format == "json":
        print(json.dumps(status_payload, indent=2))
        return

    print(f"Configured backend : {configured_backend}")
    print(f"Active backend     : {active_backend}")
    print(f"Keyring available  : {'yes' if keyring_available else 'no'}")
    print(f"Vault available    : {'yes' if crypto_available else 'no'}")
    if vault_exists:
        perm_note = f" (mode {vault_mode})" if vault_mode else ""
        print(f"Vault file         : {vault_path}{perm_note}")
    print(f"Stored credentials : {stored_state} (mode: {stored_auth_mode})")
    if env_configured:
        env_mode = "oidc" if env_oidc else "api-key"
        print(
            f"Environment override: active ({env_mode}; takes precedence over stored credentials)"
        )
    else:
        print("Environment override: none")
    if backend_error is not None:
        print_error(f"Warning: {backend_error}")


def setup_parser(subparsers: argparse._SubParsersAction[Any]) -> None:
    """Register ``imednet auth`` subcommands (``login``, ``logout``, ``status``)."""
    auth_parser = subparsers.add_parser(
        "auth",
        help="Manage stored authentication credentials.",
        description=(
            "Store, inspect, and clear iMednet credentials using the OS keyring "
            "or an encrypted 0600 local vault."
        ),
    )
    auth_sub = auth_parser.add_subparsers(dest="auth_command")

    login_parser = auth_sub.add_parser(
        "login",
        help="Store API keys or an OIDC token in the OS keyring or encrypted vault.",
    )
    login_parser.add_argument(
        "--backend",
        choices=("auto", "keyring", "vault"),
        default=None,
        help="Credential store backend to use (default: IMEDNET_CREDENTIAL_BACKEND or auto).",
    )
    login_parser.add_argument(
        "--vault-path",
        default=None,
        help="Optional filesystem path for the encrypted local vault.",
    )
    login_parser.add_argument(
        "--auth-mode",
        choices=("api-key", "oidc"),
        default=None,
        help="Authentication mode to store (api-key or oidc).",
    )
    login_parser.add_argument(
        "--from-env",
        action="store_true",
        default=False,
        help="Read credentials from IMEDNET_* environment variables without interactive prompts.",
    )
    login_parser.set_defaults(func=_handle_login)

    logout_parser = auth_sub.add_parser(
        "logout",
        help="Delete stored credentials from the persistent credential store.",
    )
    logout_parser.add_argument(
        "--backend",
        choices=("auto", "keyring", "vault", "all"),
        default="auto",
        help="Credential store backend to clear (default: auto).",
    )
    logout_parser.add_argument(
        "--vault-path",
        default=None,
        help="Optional filesystem path for the encrypted local vault.",
    )
    logout_parser.set_defaults(func=_handle_logout)

    status_parser = auth_sub.add_parser(
        "status",
        help="Show active credential backend and status without displaying secrets.",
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
        help="Optional filesystem path for the encrypted local vault.",
    )
    add_output_format(status_parser, allow_csv=False)
    status_parser.set_defaults(func=_handle_status)
