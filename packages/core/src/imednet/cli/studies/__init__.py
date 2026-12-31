"""CLI commands for managing studies."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from ..utils import register_list_command
from ..utils.args import add_output_format, resolve_output_format, resolve_study_key_with_source


def _handle_use(args: argparse.Namespace) -> None:
    """Persist the active study key in config.toml."""
    from imednet.errors.validation import ConfigurationError
    from imednet.profiles import set_active_study

    from ..decorators import redact_cli_secrets, validate_cli_path_segment
    from ..utils.output import print_error

    study_key = str(args.study_key).strip()
    validate_cli_path_segment(study_key, name="study_key")
    try:
        _, target_profile = set_active_study(study_key, profile=getattr(args, "profile", None))
    except ConfigurationError as exc:
        print_error(f"Error: {redact_cli_secrets(str(exc))}")
        sys.exit(1)

    if target_profile is not None:
        print(f"Active study set to '{study_key}' for profile '{target_profile}'.")
    else:
        print(f"Active study set to '{study_key}'.")


def _handle_status(args: argparse.Namespace) -> None:
    """Display the currently resolved active study key and its source."""
    from imednet.errors.validation import ConfigurationError

    from ..decorators import redact_cli_secrets
    from ..utils.output import display_list, print_error

    try:
        study_key, source, active_profile, config_path = resolve_study_key_with_source(
            profile=getattr(args, "profile", None),
            strict_profile=True,
        )
    except ConfigurationError as exc:
        print_error(f"Error: {redact_cli_secrets(str(exc))}")
        sys.exit(1)

    payload: dict[str, Any] = {
        "study_key": study_key,
        "source": source,
        "profile": active_profile,
        "config_path": config_path,
    }
    resolved_format = resolve_output_format(getattr(args, "output_format", None), allow_csv=False)
    if resolved_format == "json":
        print(json.dumps(payload, indent=2, sort_keys=True))
        return

    rows = [
        {"field": key, "value": "" if val is None else str(val)} for key, val in payload.items()
    ]
    display_list(
        rows,
        "active study status",
        fields=["field", "value"],
        output_format="table",
        interactive=False,
    )


def _handle_clear(args: argparse.Namespace) -> None:
    """Clear the persisted active study key from config.toml and session state."""
    import contextlib

    from imednet.errors.validation import ConfigurationError
    from imednet.profiles import clear_active_study

    from ..decorators import redact_cli_secrets
    from ..utils.output import print_error
    from ..utils.profiles import SessionStateStore

    try:
        _, target_profile, previous_study = clear_active_study(
            profile=getattr(args, "profile", None)
        )
    except ConfigurationError as exc:
        print_error(f"Error: {redact_cli_secrets(str(exc))}")
        sys.exit(1)

    session_study: str | None = None
    with contextlib.suppress(OSError):
        session_study = SessionStateStore().clear_active_study(target_profile)

    cleared_study = previous_study or session_study

    if target_profile is not None:
        if cleared_study is not None:
            print(f"Cleared active study '{cleared_study}' for profile '{target_profile}'.")
        else:
            print(f"No active study is set for profile '{target_profile}'.")
    elif cleared_study is not None:
        print(f"Cleared active study '{cleared_study}'.")
    else:
        print("No active study is set.")


def setup_parser(subparsers: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Setup the parser for this module."""
    parser = subparsers.add_parser("studies", help="Manage studies.")
    register_list_command(
        parser,
        "studies",
        "studies",
        requires_study_key=False,
        summary_fields=["study_key", "study_name", "study_type", "sponsor_key"],
    )
    studies_sub: argparse._SubParsersAction[argparse.ArgumentParser] | None = None
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            studies_sub = action
            break
    if studies_sub is None:
        studies_sub = parser.add_subparsers(dest="command")
    use_parser = studies_sub.add_parser(
        "use",
        help="Persist an active study key for subsequent CLI commands.",
    )
    use_parser.add_argument("study_key", help="Study key to persist as active.")
    use_parser.set_defaults(func=_handle_use)

    status_parser = studies_sub.add_parser(
        "status",
        help="Show the resolved active study key and its resolution source.",
    )
    add_output_format(status_parser, allow_csv=False)
    status_parser.set_defaults(func=_handle_status)

    clear_parser = studies_sub.add_parser(
        "clear",
        help="Clear the persisted active study key.",
    )
    clear_parser.set_defaults(func=_handle_clear)
