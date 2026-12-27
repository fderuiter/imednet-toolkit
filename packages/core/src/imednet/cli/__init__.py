"""iMednet Command Line Interface."""

# pylint: disable=duplicate-code

from __future__ import annotations

import argparse
import difflib
import logging
import os
import re
import sys
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

from .. import __version__
from .utils import _resolve_lazy_attr
from .utils.args import add_high_contrast, add_no_interactive, add_profile_arg, add_simulation_arg
from .utils.terminal import NON_INTERACTIVE_ENV, OUTPUT_FORMAT_ENV, SIMULATION_MODE_ENV

_PROFILE_ENV = "IMEDNET_PROFILE"
_SKIP_PROFILE_BINDING_COMMANDS: frozenset[str] = frozenset({"auth", "profile", "tui"})
_logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from ..integrations import SinkConfig
    from ..integrations.export import (
        export_to_csv,
        export_to_dataset_json,
        export_to_duckdb,
        export_to_excel,
        export_to_json,
        export_to_long_sql,
        export_to_odm,
        export_to_parquet,
        export_to_sql,
        export_to_sql_by_form,
    )
    from .decorators import with_sdk
    from .utils.args import parse_filter_args, parse_record_data_filter
    from .utils.context import get_sdk

_LAZY_ATTRS: dict[str, tuple[str, str]] = {
    "SinkConfig": ("imednet.integrations.sink_base", "SinkConfig"),
    "export_to_csv": ("imednet.integrations.export", "export_to_csv"),
    "export_to_dataset_json": ("imednet.integrations.export", "export_to_dataset_json"),
    "export_to_duckdb": ("imednet.integrations.export", "export_to_duckdb"),
    "export_to_excel": ("imednet.integrations.export", "export_to_excel"),
    "export_to_json": ("imednet.integrations.export", "export_to_json"),
    "export_to_long_sql": ("imednet.integrations.export", "export_to_long_sql"),
    "export_to_odm": ("imednet.integrations.export", "export_to_odm"),
    "export_to_parquet": ("imednet.integrations.export", "export_to_parquet"),
    "export_to_sql": ("imednet.integrations.export", "export_to_sql"),
    "export_to_sql_by_form": ("imednet.integrations.export", "export_to_sql_by_form"),
    "get_sdk": ("imednet.cli.utils.context", "get_sdk"),
    "parse_filter_args": ("imednet.cli.utils.args", "parse_filter_args"),
    "parse_record_data_filter": ("imednet.cli.utils.args", "parse_record_data_filter"),
    "with_sdk": ("imednet.cli.decorators", "with_sdk"),
}

for _lazy_name in _LAZY_ATTRS:
    globals().pop(_lazy_name, None)

__all__ = [
    "SinkConfig",
    "app",
    "export_to_csv",
    "export_to_dataset_json",
    "export_to_duckdb",
    "export_to_excel",
    "export_to_json",
    "export_to_long_sql",
    "export_to_odm",
    "export_to_parquet",
    "export_to_sql",
    "export_to_sql_by_form",
    "get_parser",
    "get_sdk",
    "parse_filter_args",
    "parse_record_data_filter",
    "with_sdk",
]

_CORE_COMMAND_SPECS: tuple[tuple[str, str, str], ...] = (
    ("auth", ".auth", "Manage stored authentication credentials."),
    ("codings", ".codings", "Manage medical codings within a study."),
    ("datadict", ".datadict", "Manage, transform, and validate study data dictionaries."),
    ("export", ".export", "Export study data to various formats."),
    ("forms", ".forms", "Manage forms."),
    ("intervals", ".intervals", "Manage intervals."),
    ("jobs", ".jobs", "Manage background jobs."),
    ("profile", ".profile", "Manage named configuration profiles."),
    ("queries", ".queries", "Manage queries."),
    ("record-revisions", ".record_revisions", "Manage record revisions."),
    ("records", ".records", "Manage records within a study."),
    ("sites", ".sites", "Manage sites."),
    ("studies", ".studies", "Manage studies."),
    ("subjects", ".subjects", "Manage subjects within a study."),
    ("users", ".users", "Manage users within a study."),
    ("variables", ".variables", "Manage variables."),
    ("visits", ".visits", "Manage visits."),
)

_KNOWN_PLUGIN_SPECS: dict[str, tuple[str, str]] = {
    "imednet_workflows.cli:setup_subject_parser": (
        "subject-data",
        "Retrieve all data for a single subject.",
    ),
    "imednet_tui.cli:setup_parser": ("tui", "Launch interactive terminal interface."),
    "imednet_workflows.veeva.cli:setup_parser": (
        "veeva",
        "Sync Subjects and Visits to Veeva Vault (experimental).",
    ),
    "imednet_workflows.cli:setup_parser": ("workflows", "Execute common data workflows."),
}


if not TYPE_CHECKING:

    def __getattr__(name: str) -> Any:
        """Lazily resolve heavy export and sink helpers on attribute access (PEP 562)."""
        if name in _LAZY_ATTRS:
            return _resolve_lazy_attr(name, _LAZY_ATTRS, __name__, globals())
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    """Return exported module attributes including lazy CLI helpers."""
    return sorted(set(globals()) | set(__all__))


_INVALID_CHOICE_RE = re.compile(r"invalid choice:\s+'([^']+)'")


class _ImednetArgumentParser(argparse.ArgumentParser):
    """ArgumentParser subclass that suggests close subcommand names on typos."""

    def error(self, message: str) -> NoReturn:
        """Print usage and error message with subcommand typo suggestions when applicable."""
        if "Did you mean" not in message and not message.startswith("argument -"):
            match = _INVALID_CHOICE_RE.search(message)
            if match is not None:
                invalid_choice = match.group(1)
                subcommand_choices: list[str] = []
                for action in self._actions:
                    if isinstance(action, argparse._SubParsersAction) and action.choices:
                        subcommand_choices.extend(str(choice) for choice in action.choices)
                if subcommand_choices:
                    suggestions = difflib.get_close_matches(
                        invalid_choice,
                        subcommand_choices,
                        n=1,
                        cutoff=0.6,
                    )
                    if suggestions:
                        message = f"{message}\nDid you mean '{suggestions[0]}'?"
        super().error(message)


def _create_root_parser() -> argparse.ArgumentParser:
    """Create the root CLI ArgumentParser with top-level flags."""
    parser = _ImednetArgumentParser(
        description="iMednet SDK Command Line Interface",
        epilog="Install optional CLI features: pip install 'imednet[cli]'",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    add_high_contrast(parser, suppress_default=False)
    add_no_interactive(parser, suppress_default=False)
    add_profile_arg(parser, suppress_default=False)
    add_simulation_arg(parser, suppress_default=False)
    return parser


def _attach_global_flags_to_leaves(
    parser: argparse.ArgumentParser,
    *,
    _seen: set[int] | None = None,
) -> None:
    """Recursively attach shared global flags to every instantiated leaf subparser."""
    if _seen is None:
        _seen = set()
    parser_id = id(parser)
    if parser_id in _seen:
        return
    _seen.add(parser_id)

    subparser_actions = [
        action for action in parser._actions if isinstance(action, argparse._SubParsersAction)
    ]
    if not subparser_actions:
        add_high_contrast(parser, suppress_default=True)
        add_no_interactive(parser, suppress_default=True)
        add_profile_arg(parser, suppress_default=True)
        add_simulation_arg(parser, suppress_default=True)
        return

    for subparser_action in subparser_actions:
        for child_parser in subparser_action.choices.values():
            _attach_global_flags_to_leaves(child_parser, _seen=_seen)


def _extract_root_command(parser: argparse.ArgumentParser, args: list[str]) -> str | None:
    """Extract the first top-level command token from *args*, skipping root flags."""
    option_map: dict[str, argparse.Action] = {}
    for action in parser._actions:
        for opt_str in action.option_strings:
            option_map[opt_str] = action

    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            return args[i + 1] if i + 1 < len(args) else None
        if arg.startswith("-") and arg != "-":
            if "=" in arg:
                i += 1
                continue
            if arg in option_map:
                opt_action = option_map[arg]
                if opt_action.nargs == 0 or isinstance(
                    opt_action,
                    (
                        argparse._StoreTrueAction,
                        argparse._StoreFalseAction,
                        argparse._HelpAction,
                    ),
                ):
                    i += 1
                else:
                    n = (
                        1
                        if opt_action.nargs is None
                        else (opt_action.nargs if isinstance(opt_action.nargs, int) else 1)
                    )
                    i += 1 + n
                continue
            i += 1
            continue
        return arg
    return None


def _populate_subparsers(
    parser: argparse.ArgumentParser,
    *,
    active_command: str | None = None,
    load_all: bool = False,
) -> argparse.ArgumentParser:
    """Register core and plugin subparsers in alphabetical order with lazy module loading."""
    import importlib.metadata

    subparsers = parser.add_subparsers(dest="command")

    registrations: list[tuple[str, str, Any]] = [
        (cmd_name, "core", (cmd_name, mod_name, cmd_help))
        for cmd_name, mod_name, cmd_help in _CORE_COMMAND_SPECS
    ]

    for entry_point in importlib.metadata.entry_points(group="imednet.cli_plugins"):
        ep_value = getattr(entry_point, "value", None)
        known_spec = _KNOWN_PLUGIN_SPECS.get(ep_value) if isinstance(ep_value, str) else None
        sort_key = known_spec[0] if known_spec is not None else entry_point.name
        registrations.append((sort_key, "plugin", (entry_point, known_spec)))

    registrations.sort(key=lambda item: item[0])

    registered_plugins: set[str] = set()
    for _, kind, payload in registrations:
        if kind == "core":
            cmd_name, mod_name, cmd_help = payload
            if load_all or active_command == cmd_name:
                mod = import_module(mod_name, __name__)  # nosem
                mod.setup_parser(subparsers)
            else:
                subparsers.add_parser(cmd_name, help=cmd_help)
            continue

        entry_point, known_spec = payload
        if not load_all and known_spec is not None and active_command != known_spec[0]:
            subparsers.add_parser(known_spec[0], help=known_spec[1])
            registered_plugins.add(entry_point.name)
            continue
        try:
            plugin_setup = entry_point.load()
            plugin_setup(subparsers)
            registered_plugins.add(entry_point.name)
        except Exception as e:
            from .decorators import _redact_secrets

            print(
                f"Warning: Failed to load CLI plugin '{entry_point.name}': {_redact_secrets(str(e))}",
                file=sys.stderr,
            )

    if "workflows" not in registered_plugins:
        workflows_parser = subparsers.add_parser(
            "workflows", help="Workflows plugin (not installed)"
        )
        workflows_parser.add_argument("args", nargs=argparse.REMAINDER)

        def workflows_stub(args: argparse.Namespace) -> None:
            print(
                "The workflows plugin is not installed. Install it with:\n"
                "  pip install imednet-workflows\n"
                "Or install the export extra (which includes imednet-workflows):\n"
                "  pip install 'imednet[export]'\n"
                "From a repository source checkout:\n"
                '  pip install -e ./packages/plugins-workflows -e "./packages/core[export]"',
                file=sys.stderr,
            )
            sys.exit(1)

        workflows_parser.set_defaults(func=workflows_stub)

    if "tui" not in registered_plugins:
        tui_parser = subparsers.add_parser(
            "tui", help="Interactive terminal interface (not installed)"
        )
        tui_parser.add_argument("args", nargs=argparse.REMAINDER)

        def tui_stub(args: argparse.Namespace) -> None:
            print(
                "The terminal interface plugin (imednet-tui) is not installed and is not yet "
                "published on PyPI. Install it from a repository source checkout:\n"
                '  pip install -e ./packages/plugins-tui -e "./packages/core[tui]"',
                file=sys.stderr,
            )
            sys.exit(1)

        tui_parser.set_defaults(func=tui_stub)

    subparsers._choices_actions.sort(key=lambda action: action.dest)
    sorted_choices = sorted(subparsers._name_parser_map.items())
    subparsers._name_parser_map.clear()
    subparsers._name_parser_map.update(sorted_choices)

    _attach_global_flags_to_leaves(parser)
    return parser


def get_parser() -> argparse.ArgumentParser:
    """Return the main argparse.ArgumentParser for the CLI."""
    parser = _create_root_parser()
    return _populate_subparsers(parser, load_all=True)


def _build_scoped_parser(args: list[str]) -> argparse.ArgumentParser:
    """Build a CLI parser loading only the subcommand targeted by *args*."""
    parser = _create_root_parser()
    active_command = _extract_root_command(parser, args)
    return _populate_subparsers(parser, active_command=active_command, load_all=False)


def _find_active_subparser(
    parser: argparse.ArgumentParser, args: list[str]
) -> argparse.ArgumentParser:
    """Locate the active subparser context based on the CLI argument list."""
    current_parser = parser
    remaining_args = list(args)

    while True:
        subparser_action: argparse._SubParsersAction[Any] | None = None
        for action in current_parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                subparser_action = action
                break

        if subparser_action is None:
            break

        option_map: dict[str, argparse.Action] = {}
        for action in current_parser._actions:
            for opt_str in action.option_strings:
                option_map[opt_str] = action

        matched_subparser: argparse.ArgumentParser | None = None
        consumed_idx = len(remaining_args)

        i = 0
        while i < len(remaining_args):
            arg = remaining_args[i]

            if arg in subparser_action.choices:
                matched_subparser = subparser_action.choices[arg]
                consumed_idx = i + 1
                break

            if arg.startswith("-"):
                if "=" in arg:
                    opt, _, _ = arg.partition("=")
                    if opt in option_map:
                        i += 1
                        continue
                if arg in option_map:
                    opt_action = option_map[arg]
                    if opt_action.nargs == 0 or isinstance(
                        opt_action,
                        (
                            argparse._StoreTrueAction,
                            argparse._StoreFalseAction,
                            argparse._HelpAction,
                        ),
                    ):
                        i += 1
                    else:
                        n = (
                            1
                            if opt_action.nargs is None
                            else (opt_action.nargs if isinstance(opt_action.nargs, int) else 1)
                        )
                        i += 1 + n
                    continue

            i += 1

        if matched_subparser is None:
            break

        current_parser = matched_subparser
        remaining_args = remaining_args[consumed_idx:]

    return current_parser


def _find_dotenv_stdlib(start_dir: Path | None = None) -> Path | None:
    """Walk up from *start_dir* (or CWD) looking for a ``.env`` file."""
    current = (start_dir if start_dir is not None else Path.cwd()).resolve()
    for directory in (current, *current.parents):
        candidate = directory / ".env"
        if candidate.is_file():
            return candidate
    return None


def _parse_dotenv_stdlib(path: Path) -> dict[str, str]:
    """Minimal stdlib ``.env`` parser fallback when ``python-dotenv`` is not installed."""
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") and len(line) > 7:
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, _, raw_val = line.partition("=")
        key = key.strip()
        if not key or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
            continue
        val = raw_val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            quote = val[0]
            inner = val[1:-1]
            if quote == '"':
                inner = (
                    inner.replace("\\n", "\n")
                    .replace("\\r", "\r")
                    .replace("\\t", "\t")
                    .replace('\\"', '"')
                    .replace("\\\\", "\\")
                )
            val = inner
        elif " #" in val:
            val = val.split(" #", 1)[0].rstrip()
        values[key] = val
    return values


def _read_dotenv_values() -> dict[str, str]:
    """Read ``.env`` key/value pairs using ``python-dotenv`` or the stdlib fallback."""
    try:
        from dotenv import dotenv_values, find_dotenv
    except ImportError:
        dotenv_file = _find_dotenv_stdlib()
        if dotenv_file is None:
            return {}
        return _parse_dotenv_stdlib(dotenv_file)

    dotenv_path = find_dotenv(usecwd=True)
    if not dotenv_path:
        return {}
    raw_values = dotenv_values(dotenv_path)
    return {key: value for key, value in raw_values.items() if value is not None}


def _load_cli_dotenv_values() -> dict[str, str]:
    """Safely read ``.env`` key/value pairs without mutating ``os.environ``."""
    try:
        return _read_dotenv_values()
    except Exception as exc:
        _logger.debug(
            "Skipping .env load due to %s while reading environment file",
            type(exc).__name__,
        )
        return {}


def app(args: list[str] | None = None) -> None:
    """Main entrypoint for the CLI."""
    if args is None:
        args = sys.argv[1:]

    old_high_contrast = os.environ.get("IMEDNET_HIGH_CONTRAST")
    old_output_format = os.environ.get(OUTPUT_FORMAT_ENV)
    old_non_interactive = os.environ.get(NON_INTERACTIVE_ENV)
    old_simulation_mode = os.environ.get(SIMULATION_MODE_ENV)
    old_profile = os.environ.get(_PROFILE_ENV)

    integrations_logger = logging.getLogger("imednet.integrations")
    pkg_logger = logging.getLogger("imednet")
    root_logger = logging.getLogger()
    cli_log_handler: logging.Handler | None = None
    if not any(
        not isinstance(handler, logging.NullHandler)
        for handler in (*integrations_logger.handlers, *pkg_logger.handlers, *root_logger.handlers)
    ):
        cli_log_handler = logging.StreamHandler(sys.stderr)
        cli_log_handler.setLevel(logging.WARNING)
        cli_log_handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        integrations_logger.addHandler(cli_log_handler)

    try:
        parser = _build_scoped_parser(args)
        parsed = parser.parse_args(args)
        dotenv_values = _load_cli_dotenv_values()

        effective_env_format = (
            old_output_format
            if old_output_format is not None
            else dotenv_values.get(OUTPUT_FORMAT_ENV)
        )

        if parsed.high_contrast and getattr(parsed, "command", None) != "tui":
            os.environ["IMEDNET_HIGH_CONTRAST"] = "1"
        elif old_high_contrast is None and "IMEDNET_HIGH_CONTRAST" in dotenv_values:
            os.environ["IMEDNET_HIGH_CONTRAST"] = dotenv_values["IMEDNET_HIGH_CONTRAST"]

        if getattr(parsed, "no_interactive", False):
            os.environ[NON_INTERACTIVE_ENV] = "1"
        elif old_non_interactive is None and NON_INTERACTIVE_ENV in dotenv_values:
            os.environ[NON_INTERACTIVE_ENV] = dotenv_values[NON_INTERACTIVE_ENV]

        if getattr(parsed, "simulation", False):
            os.environ[SIMULATION_MODE_ENV] = "1"

        selected_profile = getattr(parsed, "profile", None)
        if isinstance(selected_profile, str) and selected_profile.strip():
            os.environ[_PROFILE_ENV] = selected_profile.strip()

        explicit_format = getattr(parsed, "output_format", None)
        if explicit_format is None:
            explicit_format = getattr(parsed, "format", None)

        if explicit_format in {"json", "csv"}:
            os.environ[OUTPUT_FORMAT_ENV] = explicit_format
        elif explicit_format in {"table", "text", "md"}:
            os.environ.pop(OUTPUT_FORMAT_ENV, None)
        elif effective_env_format is not None and effective_env_format.strip().lower() in {
            "json",
            "csv",
        }:
            os.environ[OUTPUT_FORMAT_ENV] = effective_env_format.strip().lower()

        from contextlib import ExitStack

        from imednet.config import dotenv_fallback_context

        from .decorators import cli_execution_guard

        with dotenv_fallback_context(dotenv_values), cli_execution_guard():
            if hasattr(parsed, "func"):
                with ExitStack() as profile_stack:
                    if getattr(parsed, "command", None) not in _SKIP_PROFILE_BINDING_COMMANDS:
                        from imednet.core.context import base_url_context, profile_context
                        from imednet.errors.validation import ConfigurationError
                        from imednet.profiles import load_config_registry

                        requested_profile = (
                            selected_profile.strip()
                            if isinstance(selected_profile, str) and selected_profile.strip()
                            else (os.environ.get(_PROFILE_ENV, "").strip() or None)
                        )
                        try:
                            resolved_profile, resolved_spec = (
                                load_config_registry().resolve_profile(requested_profile)
                            )
                        except ConfigurationError as exc:
                            from .decorators import _redact_secrets
                            from .utils.output import print_error

                            print_error(f"Configuration Error: {_redact_secrets(str(exc))}")
                            sys.exit(1)
                        if resolved_profile is not None:
                            profile_stack.enter_context(profile_context(resolved_profile))
                        if (
                            resolved_spec is not None
                            and resolved_spec.base_url
                            and not os.environ.get("IMEDNET_BASE_URL", "").strip()
                        ):
                            profile_stack.enter_context(base_url_context(resolved_spec.base_url))
                    parsed.func(parsed)
            else:
                active_parser = _find_active_subparser(parser, args)
                active_parser.print_help()
    finally:
        if cli_log_handler is not None:
            integrations_logger.removeHandler(cli_log_handler)
        if old_high_contrast is not None:
            os.environ["IMEDNET_HIGH_CONTRAST"] = old_high_contrast
        else:
            os.environ.pop("IMEDNET_HIGH_CONTRAST", None)
        if old_output_format is not None:
            os.environ[OUTPUT_FORMAT_ENV] = old_output_format
        else:
            os.environ.pop(OUTPUT_FORMAT_ENV, None)
        if old_non_interactive is not None:
            os.environ[NON_INTERACTIVE_ENV] = old_non_interactive
        else:
            os.environ.pop(NON_INTERACTIVE_ENV, None)
        if old_simulation_mode is not None:
            os.environ[SIMULATION_MODE_ENV] = old_simulation_mode
        else:
            os.environ.pop(SIMULATION_MODE_ENV, None)
        if old_profile is not None:
            os.environ[_PROFILE_ENV] = old_profile
        else:
            os.environ.pop(_PROFILE_ENV, None)


if __name__ == "__main__":
    app()
