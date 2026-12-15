"""CLI commands for managing studies."""

from __future__ import annotations

import argparse
import sys

from ..utils import register_list_command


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
