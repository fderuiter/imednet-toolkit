"""``imednet veeva``: set up, preview, sync, report and export."""

from __future__ import annotations

import argparse
import getpass
import sys
import webbrowser
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from imednet.errors import ConfigurationError
from imednet.spi.cli import (
    add_mask_phi_arg,
    add_no_interactive,
    add_output_format,
    add_simulation_arg,
    add_study_key_args,
    display_list,
    emit_json,
    fetching_status,
    flush_stdout,
    is_non_interactive,
    print_error,
    resolve_output_format,
    resolve_study_key,
    simulation_mode_context,
    supports_interactive_stdin,
    with_sdk,
    write_stdout,
)

from .._workflow_helpers import is_simulation_mode_active
from ..wizard import print_progress, prompt_confirm, prompt_input
from .client import VeevaClient, VeevaCredentials, validate_host
from .config import (
    VeevaStudyConfig,
    resolve_config_path,
    save_config,
    write_private_text,
)
from .connector import (
    SyncReport,
    VeevaConnector,
    adapt_mapping,
    fetch_source,
    find_status_field,
    list_vault_studies,
    read_history,
)
from .dashboard import build_dashboard, render_dashboard
from .export import export_vault
from .planner import PlannedChange, SourceData, SyncAction, SyncPlan
from .session import environment_credentials, open_connector

if TYPE_CHECKING:
    from imednet import ImednetSDK

ACTION_LABELS = {
    SyncAction.CREATE: "Create",
    SyncAction.LINK: "Link existing",
    SyncAction.UPDATE: "Update",
    SyncAction.UNCHANGED: "In sync",
    SyncAction.BLOCKED: "Needs attention",
}
SIMULATION_NOTICE = "Simulation: using an in-memory Vault. Nothing leaves this computer."


def _can_prompt(options: argparse.Namespace) -> bool:
    return (
        not getattr(options, "no_interactive", False)
        and not is_non_interactive()
        and supports_interactive_stdin()
    )


def _say(message: str = "") -> None:
    write_stdout(message)


def _credentials(options: argparse.Namespace) -> VeevaCredentials:
    """Return credentials from the environment, or ask for them when a person is there."""
    if VeevaCredentials.from_env() is not None or not _can_prompt(options):
        return environment_credentials()
    username = prompt_input("Vault user name", allow_clear=False)
    return VeevaCredentials(
        username=username, password=getpass.getpass("Vault password (hidden): ")
    )


@contextmanager
def _connector(
    sdk: ImednetSDK, study_key: str, options: argparse.Namespace, source: SourceData | None = None
) -> Iterator[VeevaConnector]:
    """Connect to the Vault this Study is mapped to, or to a simulated one."""
    if is_simulation_mode_active(sdk):
        print_progress(SIMULATION_NOTICE)
        source = source or fetch_source(sdk, study_key)
    connector = open_connector(
        study_key,
        source or SourceData((), (), ()),
        sdk=sdk,
        credentials=lambda: _credentials(options),
        config_path=_config_path(sdk, study_key, options),
    )
    with connector.client:
        yield connector


def _config_path(sdk: ImednetSDK, study_key: str, options: argparse.Namespace) -> Path:
    explicit = getattr(options, "config", None)
    return Path(explicit).expanduser() if explicit else resolve_config_path(study_key, sdk=sdk)


# --- setup -----------------------------------------------------------------------------------


def _ask(options: argparse.Namespace, name: str, question: str, default: str | None = None) -> str:
    """Return a setup answer from its flag, or ask for it."""
    given = getattr(options, name)
    if given:
        return str(given)
    if not _can_prompt(options):
        raise ConfigurationError(f"Pass --{name.replace('_', '-')} when prompts are unavailable.")
    return prompt_input(question, default=default, allow_clear=False).strip()


def _choose_study(client: VeevaClient, study_key: str, options: argparse.Namespace) -> str:
    """Return the Vault Study's record ID, chosen by ID or by name."""
    studies = list_vault_studies(client)
    if not studies:
        raise ConfigurationError("This Vault user cannot see any Study.")

    def find(answer: str) -> str | None:
        if answer in studies:
            return answer
        named = [key for key, name in studies.items() if name.casefold() == answer.casefold()]
        return named[0] if len(named) == 1 else None

    if options.vault_study:
        found = find(options.vault_study)
        if found is None:
            raise ConfigurationError(f"No single Vault Study matches '{options.vault_study}'.")
        return found
    default = find(study_key)
    if default is None:
        print_progress("Vault Studies you can see:")
        for name in sorted(studies.values()):
            print_progress(f"  {name}")
    while True:
        answer = _ask(
            options, "vault_study", "Vault Study name or ID", studies[default] if default else None
        )
        found = find(answer)
        if found:
            return found
        print_error(f"No single Vault Study matches '{answer}'. Try its record ID.")


def _map_statuses(
    connector: VeevaConnector, source: SourceData, options: argparse.Namespace
) -> dict[str, str]:
    """Map every iMednet Subject status in use, asking only where Vault has no clear match."""
    suggested, values = connector.suggest_status_map()
    by_label = {label.casefold(): name for name, label in values.items()}
    in_use = {str(s.subject_status) for s in source.subjects if s.subject_status}
    for status in sorted(in_use - set(suggested)):
        if not values or not _can_prompt(options):
            print_progress(f"Status '{status}' is not mapped. Add it to status_map.")
            continue
        print_progress(f"Vault statuses: {', '.join(values.values())}")
        while True:
            answer = prompt_input(
                f"Vault status for iMednet '{status}' (Enter to leave it unset)", default=""
            ).strip()
            if not answer or answer in values or answer.casefold() in by_label:
                suggested[status] = by_label.get(answer.casefold(), answer)
                break
            print_error(f"'{answer}' is not one of this Vault's statuses.")
    return suggested


def _setup(sdk: ImednetSDK, study_key: str, options: argparse.Namespace) -> None:
    if is_simulation_mode_active(sdk):
        _say(f"Simulation needs no setup. Try: imednet veeva sync {study_key} --simulation")
        return
    path = _config_path(sdk, study_key, options)
    may_write = (
        options.replace
        or not path.exists()
        or (_can_prompt(options) and prompt_confirm(f"Replace the mapping at {path}?"))
    )
    if not may_write:
        raise ConfigurationError(f"A mapping already exists at {path}. Pass --replace.")
    host = validate_host(_ask(options, "vault_dns", "Vault DNS (mycompany-ctms.veevavault.com)"))
    vault_id = _ask(options, "vault_id", "Vault ID (number)")
    if not vault_id.isdigit():
        raise ConfigurationError("The Vault ID must be a number.")
    source = fetch_source(sdk, study_key)
    with VeevaClient(host, int(vault_id), _credentials(options)) as client:
        config = VeevaStudyConfig(
            study_key=study_key,
            vault_dns=host,
            vault_id=int(vault_id),
            vault_study_id=_choose_study(client, study_key, options),
        )
        if not options.visits:
            config.visits = None
        connector = VeevaConnector(client, config)
        _fit_mapping(connector)
        config.status_map = _map_statuses(connector, source, options)
        save_config(config, path)
        _say(f"Saved {path}")
        ready = _print_issues(connector)
    _say(
        f"Next: imednet veeva sync {study_key}"
        if ready
        else f"Edit the file, then run: imednet veeva check {study_key}"
    )


def _fit_mapping(connector: VeevaConnector) -> None:
    """Adjust the default field names to what this Vault actually has."""
    subjects = connector.config.subjects
    meta = connector.describe(subjects.object_name)
    status_field = find_status_field(meta)
    if status_field and status_field not in subjects.fields:
        subjects.fields.pop("subject_status__clin", None)
        subjects.fields[status_field] = "subject_status"
    dropped = adapt_mapping(subjects, meta)
    if connector.config.visits is not None:
        visits = connector.config.visits
        dropped += adapt_mapping(visits, connector.describe(visits.object_name))
    if dropped:
        print_progress(f"Left out, because this Vault cannot accept them: {', '.join(dropped)}")


# --- check, sync, status ---------------------------------------------------------------------


def _print_issues(connector: VeevaConnector) -> bool:
    """Print readiness problems. Return True when nothing stops a sync."""
    issues = connector.check()
    for issue in issues:
        _say(f"{issue.level.title()}: {issue.message}")
    ready = all(issue.level != "error" for issue in issues)
    _say("Ready to sync." if ready else "Not ready to sync.")
    return ready


def _check(sdk: ImednetSDK, study_key: str, options: argparse.Namespace) -> None:
    with _connector(sdk, study_key, options) as connector:
        if resolve_output_format(options.output_format) == "json":
            issues = connector.check()
            emit_json([{"level": i.level, "message": i.message} for i in issues], "veeva_check")
            ready = all(i.level != "error" for i in issues)
        else:
            ready = _print_issues(connector)
    if not ready:
        sys.exit(1)


def _row(
    change: PlannedChange, error: str | None = None, *, applied: bool = False
) -> dict[str, Any]:
    """Describe one decision for JSON output."""
    return {
        "type": change.kind,
        "action": change.action.value,
        "subjectKey": change.subject_label,
        "siteName": change.site_label,
        "visit": change.visit_label,
        "key": change.key,
        "vaultRecordId": change.record_id,
        "changes": [
            {"field": c.field, "label": c.label, "before": c.before, "after": c.after}
            for c in change.changes
        ],
        "reason": error or change.reason,
        "applied": applied,
    }


def _describe_change(change: PlannedChange) -> str:
    if change.reason:
        return change.reason
    parts = [
        f"{c.label}: {c.before} -> {c.after}" if c.before else f"{c.label}: {c.after}"
        for c in change.changes
    ]
    return "; ".join(parts) or "Set EDC ID"


def _print_plan(plan: SyncPlan, *, show_all: bool) -> None:
    rows = [
        {
            "action": ACTION_LABELS[change.action],
            "type": change.kind.title(),
            "subject": change.subject_label,
            "visit": change.visit_label or "",
            "details": _describe_change(change)
            if change.action is not SyncAction.UNCHANGED
            else "",
        }
        for change in plan.changes
        if show_all or change.action is not SyncAction.UNCHANGED
    ]
    if rows:
        display_list(rows, "changes", interactive=False, output_format="table")
    counts = plan.counts
    _say(", ".join(f"{label}: {counts[action.value]}" for action, label in ACTION_LABELS.items()))
    for warning in plan.warnings:
        _say(f"Warning: {warning}")


def _print_report(report: SyncReport) -> None:
    for change, error in report.failed:
        name = " / ".join(filter(None, (change.subject_label, change.visit_label)))
        _say(f"Failed: {name}: {error}")
    _say(
        f"Written: {len(report.applied)}, failed: {len(report.failed)}, "
        f"needs attention: {report.blocked}, already in sync: {report.unchanged}"
    )
    if report.history_error:
        print_error(f"Vault was updated, but the history was not saved ({report.history_error}).")


def _confirm_apply(plan: SyncPlan, connector: VeevaConnector, options: argparse.Namespace) -> bool:
    if options.yes:
        return True
    if not _can_prompt(options) or resolve_output_format(options.output_format) == "json":
        raise ConfigurationError("Nothing was written. Pass --yes to apply without a prompt.")
    return prompt_confirm(f"Write {len(plan.writes)} rows to {connector.config.vault_dns}?")


def _sync(sdk: ImednetSDK, study_key: str, options: argparse.Namespace) -> None:
    as_json = resolve_output_format(options.output_format) == "json"
    source = _fetch(sdk, study_key, options)
    with _connector(sdk, study_key, options, source) as connector:
        plan = connector.plan(source)
        if not as_json:
            _print_plan(plan, show_all=options.all)
        if not options.apply or not plan.writes:
            incomplete = options.apply and plan.counts[SyncAction.BLOCKED.value] > 0
            if as_json:
                emit_json(
                    [_row(change) for change in plan.changes],
                    "veeva_sync",
                    status="partial" if incomplete else "complete",
                )
            elif plan.writes:
                _say("Preview only. Add --apply to write these changes.")
            if incomplete:
                flush_stdout()
                sys.exit(1)
            return
        if not _confirm_apply(plan, connector, options):
            _say("Nothing was written.")
            return
        report = connector.apply(plan, on_progress=_report_progress)
    if as_json:
        failed = {id(change): error for change, error in report.failed}
        written = {id(change) for change in report.applied}
        emit_json(
            [_row(c, failed.get(id(c)), applied=id(c) in written) for c in plan.changes],
            "veeva_sync",
            status="complete" if report.complete else "partial",
        )
    else:
        _print_report(report)
    if not report.complete:
        flush_stdout()
        sys.exit(1)


def _report_progress(done: int, total: int) -> None:
    if done == total or done % 500 == 0:
        print_progress(f"Processed {done} of {total}")


def _fetch(sdk: ImednetSDK, study_key: str, options: argparse.Namespace) -> SourceData:
    if resolve_output_format(options.output_format) == "json":
        return fetch_source(sdk, study_key)
    with fetching_status("Sites, Subjects and Visits", study_key):
        return fetch_source(sdk, study_key)


def _status(sdk: ImednetSDK, study_key: str, options: argparse.Namespace) -> None:
    runs = read_history(_config_path(sdk, study_key, options))[::-1][: options.limit]
    if resolve_output_format(options.output_format) == "json":
        emit_json(runs, "veeva_status")
        return
    columns = ("finishedAt", "vaultId", "applied", "failed", "blocked", "unchanged")
    display_list(
        [{name: run.get(name) for name in columns} for run in runs],
        "sync runs",
        empty_msg="This Study has not been synced from this computer yet.",
        interactive=False,
        output_format="table",
    )


# --- dashboard and export --------------------------------------------------------------------


def _dashboard(sdk: ImednetSDK, study_key: str, options: argparse.Namespace) -> None:
    as_json = resolve_output_format(options.output_format) == "json"
    source = _fetch(sdk, study_key, options)
    with _connector(sdk, study_key, options, source) as connector:
        data = build_dashboard(
            source, connector.plan(source), simulated=is_simulation_mode_active(sdk)
        )
    if as_json and not options.output:
        emit_json([data.to_dict()], "veeva_dashboard")
        return
    path = Path(options.output or f"{study_key}-vault-dashboard.html").expanduser().resolve()
    write_private_text(path, render_dashboard(data))
    if as_json:
        emit_json([data.to_dict()], "veeva_dashboard")
    else:
        _say(f"Saved {path}")
    if options.open:
        webbrowser.open(path.as_uri())


def _export(sdk: ImednetSDK, study_key: str, options: argparse.Namespace) -> None:
    folder = Path(options.output_dir).expanduser().resolve()
    with _connector(sdk, study_key, options) as connector:
        result = export_vault(
            connector.client,
            connector.config,
            folder,
            mask_phi=options.mask_phi,
            on_object=lambda name: print_progress(f"Reading {name}"),
        )
    rows = [{"object": name, "rows": count, "note": ""} for name, count in result.rows.items()]
    rows += [
        {"object": n, "rows": 0, "note": f"Skipped: {why}"} for n, why in result.skipped.items()
    ]
    if resolve_output_format(options.output_format) == "json":
        emit_json(rows, "veeva_export")
        return
    display_list(rows, "Vault objects", interactive=False, output_format="table")
    _say(f"Saved to {folder}")


# --- parser ----------------------------------------------------------------------------------

Command = Callable[["ImednetSDK", str, argparse.Namespace], None]


def _add_command(
    subparsers: argparse._SubParsersAction[Any], name: str, summary: str, command: Command
) -> argparse.ArgumentParser:
    parser: argparse.ArgumentParser = subparsers.add_parser(name, help=summary, description=summary)
    add_study_key_args(parser)
    parser.add_argument(
        "--config", metavar="FILE", help="Mapping file to use instead of the default."
    )
    add_output_format(parser)
    add_simulation_arg(parser)
    add_no_interactive(parser)

    @with_sdk
    def run(sdk: ImednetSDK, study_key: str, options: argparse.Namespace) -> None:
        command(sdk, study_key, options)

    def handle(args: argparse.Namespace) -> None:
        study_key = resolve_study_key(parser, args)
        with simulation_mode_context(bool(getattr(args, "simulation", False))):
            run(study_key=study_key or "", options=args)

    parser.set_defaults(func=handle)
    return parser


def setup_parser(subparsers: argparse._SubParsersAction[Any]) -> None:
    """Register ``imednet veeva`` and its subcommands."""
    veeva = subparsers.add_parser(
        "veeva",
        help="Sync Subjects and Visits to Veeva Vault (experimental).",
        description=(
            "Sync iMednet Subjects and Visits to Veeva Vault Clinical Operations, and report on "
            "both. Experimental: try it on a sandbox Vault first."
        ),
    )
    commands = veeva.add_subparsers(dest="veeva_command", metavar="COMMAND", required=True)

    setup = _add_command(
        commands, "setup", "Connect a Study to a Vault and save the mapping.", _setup
    )
    setup.add_argument(
        "--vault-dns", help="Vault host name, such as mycompany-ctms.veevavault.com."
    )
    setup.add_argument("--vault-id", help="Numeric Vault ID.")
    setup.add_argument("--vault-study", help="Vault Study name or record ID.")
    setup.add_argument(
        "--visits",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Sync Visits as well as Subjects (default: enabled).",
    )
    setup.add_argument("--replace", action="store_true", help="Replace an existing mapping file.")

    _add_command(commands, "check", "Check the mapping against the Vault. Read-only.", _check)

    sync = _add_command(commands, "sync", "Preview changes, or write them with --apply.", _sync)
    sync.add_argument("--apply", action="store_true", help="Write the changes to Vault.")
    sync.add_argument("--yes", action="store_true", help="With --apply, skip the confirmation.")
    sync.add_argument("--all", action="store_true", help="Also list rows that are in sync.")

    status = _add_command(commands, "status", "Show recent syncs run from this computer.", _status)
    status.add_argument("--limit", type=int, default=10, help="Number of runs (default: 10).")

    board = _add_command(commands, "dashboard", "Save an HTML dashboard for a Study.", _dashboard)
    board.add_argument("--output", metavar="FILE", help="File to write (default: in this folder).")
    board.add_argument("--open", action="store_true", help="Open it in your browser.")

    export = _add_command(commands, "export", "Save Vault records as CSV for BI tools.", _export)
    export.add_argument("--output-dir", metavar="DIR", required=True, help="Folder for the files.")
    add_mask_phi_arg(export, help="Mask text on Subject-level records (default: enabled).")
