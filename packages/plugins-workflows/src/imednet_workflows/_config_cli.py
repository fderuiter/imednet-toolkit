"""Dedicated workflow CLI subcommands for study configuration version store management."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from typing import Any

from imednet.spi.cli import (
    add_output_format,
    emit_json,
    print_error,
    redact_cli_secrets,
    resolve_output_format,
)

from .config_version_control import ConfigVersionStore


def _active_env_override_name() -> str | None:
    """Return the active explicit encryption override environment variable name, if set."""
    for env_name in ("IMEDNET_CONFIG_ENCRYPTION_KEY", "IMEDNET_ENCRYPTION_KEY"):
        val = os.environ.get(env_name)
        if val and val.strip():
            return env_name
    return None


def setup_config_parsers(
    sub: argparse._SubParsersAction[Any],
    *,
    emit_line: Callable[..., None],
) -> None:
    """Register ``config`` management subcommands under ``imednet workflows``."""
    config_parser = sub.add_parser(
        "config",
        help="Manage ConfigVersionStore local encryption key ring and configuration ledger.",
    )
    config_sub = config_parser.add_subparsers(dest="config_command")
    config_parser.set_defaults(func=lambda _args: config_parser.print_help())

    rotate_parser = config_sub.add_parser(
        "rotate-key",
        help=(
            "Generate a new Fernet key and prepend it to the local 0600 key-ring file "
            "while retaining prior keys for read-only historical decryption."
        ),
    )
    rotate_parser.add_argument(
        "--db-path",
        dest="db_path",
        default=None,
        help=(
            "Base ConfigVersionStore SQLite path whose parent directory holds the local "
            "key-ring file (defaults to IMEDNET_CONFIG_DB_PATH or ~/.imednet/config_versions.sqlite3)."
        ),
    )
    add_output_format(rotate_parser)

    def _handle_rotate_key(args: argparse.Namespace) -> None:
        resolved_format = resolve_output_format(getattr(args, "output_format", None))
        try:
            store = ConfigVersionStore(db_path=getattr(args, "db_path", None))
            key_count = store.rotate_encryption_key()
            keyring_path = store.keyring_path
        except Exception as exc:
            print_error(f"Error: {redact_cli_secrets(str(exc))}")
            sys.exit(1)

        override_env = _active_env_override_name()
        if resolved_format == "json":
            item: dict[str, Any] = {
                "keyringPath": str(keyring_path),
                "keyCount": key_count,
                "rotated": True,
            }
            if override_env is not None:
                item["envOverride"] = override_env
            emit_json([item], "config_keyring_rotation")
            return

        emit_line(
            f"Rotated local config encryption key ring at {keyring_path} (active keys: {key_count})."
        )
        if override_env is not None:
            emit_line(
                f"Note: {override_env} is currently set and overrides the local key-ring file."
            )

    rotate_parser.set_defaults(func=_handle_rotate_key)
