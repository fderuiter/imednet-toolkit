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

from imednet.errors import ConfigurationError, ImednetError
from imednet.spi.cli import (
    add_mask_phi_arg,
    add_no_interactive,
    add_output_format,
    add_simulation_arg,
    add_study_key_args,
    cli_secret_context,
    display_list,
    emit_json,
    fetching_status,
    flush_stdout,
    is_non_interactive,
    print_error,
    redact_cli_secrets,
    resolve_output_format,
    resolve_study_key,
    simulation_mode_context,
    supports_interactive_stdin,
    with_sdk,
    write_stdout,
)

from .._workflow_helpers import is_simulation_mode_active
from ..wizard import print_progress, prompt_confirm, prompt_input
from .cli_auth import setup_auth_parser
from .cli_mapping import (
    ask_for_matches,
    item_row,
    print_fields,
    print_objects,
    print_review,
    save_fields,
)
from .client import ObjectSummary, VeevaApiError, VeevaClient, VeevaCredentials, validate_host
from .config import (
    ObjectMapping,
    VeevaStudyConfig,
    load_config,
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
from .discovery import (
    VaultSetup,
    connector_objects,
    field_rows,
    find_objects,
    inspect_vault,
    matches_search,
    object_row,
    resolve_object,
)
from .export import export_vault
from .mapping import MappingEditor, confident_field
from .planner import PlannedChange, SourceData, SyncAction, SyncPlan
from .session import (
    VeevaSessionAuth,
    environment_credentials,
    open_connector,
    resolve_veeva_credentials,
)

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


def _record_secrets(options: argparse.Namespace, *values: str | None) -> None:
    bag: set[str] | None = getattr(options, "_veeva_secrets", None)
    if bag is None:
        bag = set()
        options._veeva_secrets = bag  # noqa: SLF001
    for value in values:
        if value:
            bag.add(value)


def _prompt_credentials(options: argparse.Namespace) -> VeevaCredentials:
    """Prompt for Vault credentials interactively, or raise if prompts are unavailable."""
    if not _can_prompt(options):
        return environment_credentials()
    username = prompt_input("Vault user name", allow_clear=False)
    password = getpass.getpass("Vault password (hidden): ")
    creds = VeevaCredentials(username=username, password=password)
    _record_secrets(options, *creds.secret_values())
    return creds


def _credentials(
    options: argparse.Namespace,
    *,
    sdk: Any = None,
    host: str | None = None,
    vault_id: int | None = None,
) -> VeevaCredentials:
    """Resolve credentials from profile-scoped store, environment, or interactive prompt."""
    if host is not None and vault_id is not None:
        resolved = resolve_veeva_credentials(host, vault_id, sdk=sdk)
        if resolved is not None:
            _record_secrets(options, *resolved.secret_values())
            return resolved
        return _prompt_credentials(options)
    if VeevaCredentials.from_env() is not None or not _can_prompt(options):
        creds = environment_credentials()
        _record_secrets(options, *creds.secret_values())
        return creds
    return _prompt_credentials(options)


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
        credentials=VeevaSessionAuth(
            on_missing=lambda _host, _vault_id: _prompt_credentials(options)
        ),
        config_path=_config_path(sdk, study_key, options),
    )
    _record_secrets(options, *connector.client.active_secrets())
    try:
        with cli_secret_context(*connector.client.active_secrets()), connector.client:
            yield connector
    finally:
        _record_secrets(options, *connector.client.active_secrets())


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
    creds = _credentials(options, sdk=sdk, host=host, vault_id=int(vault_id))
    client = VeevaClient(host, int(vault_id), creds)
    try:
        with cli_secret_context(*client.active_secrets()), client:
            config = VeevaStudyConfig(
                study_key=study_key,
                vault_dns=host,
                vault_id=int(vault_id),
                vault_study_id=_choose_study(client, study_key, options),
            )
            if not options.visits:
                config.visits = None
            _use_vault_objects(client, config, options)
            connector = VeevaConnector(client, config)
            _fit_mapping(connector)
            config.status_map = _map_statuses(connector, source, options)
            _match_rest(connector, source, options)
            save_config(config, path)
            _say(f"Saved {path}")
            ready = _print_issues(connector)
    finally:
        _record_secrets(options, *client.active_secrets())
    _say(
        f"Next: imednet veeva sync {study_key}"
        if ready
        else f"See what to fix: imednet veeva map {study_key}"
    )


def _match_rest(connector: VeevaConnector, source: SourceData, options: argparse.Namespace) -> None:
    """Offer matches for whatever setup could not settle by itself."""
    editor = MappingEditor(connector, source)
    items = [i for i in editor.review() if i.needs_attention and i.section != "status"]
    if items and _can_prompt(options):
        _say(f"{len(items)} more to look at. You can change these later.")
        ask_for_matches(editor, items, prompt_input)
    elif items:
        print_progress(
            f"{len(items)} more to look at: imednet veeva map {connector.config.study_key}"
        )


def _use_vault_objects(
    client: VeevaClient, config: VeevaStudyConfig, options: argparse.Namespace
) -> None:
    """Choose the Subject and Visit objects by flag, or by what this Vault has."""
    try:
        catalog = client.objects()
    except VeevaApiError as exc:
        print_progress(f"Could not list this Vault's objects: {exc.vault_message}")
        return
    subject, visit = find_objects(catalog)
    if options.subject_object:
        subject = resolve_object(catalog, options.subject_object)
    if options.visit_object:
        visit = resolve_object(catalog, options.visit_object)
    if subject is None:
        raise ConfigurationError(
            "This Vault has no Subject object that you can see. Pass --subject-object."
        )
    config.subjects.object_name = subject
    if config.visits is not None and visit is None:
        print_progress("This Vault has no Subject Visit object, so Visits are left out.")
        config.visits = None
    elif config.visits is not None and visit is not None:
        config.visits.object_name = visit


def _fit_mapping(connector: VeevaConnector) -> None:
    """Adjust the default field names to what this Vault actually has."""
    subjects = connector.config.subjects
    status_field = find_status_field(connector.describe(subjects.object_name))
    if status_field and status_field not in subjects.fields:
        subjects.fields.pop("subject_status__clin", None)
        subjects.fields[status_field] = "subject_status"
    _fit_fields(connector, "subjects", subjects)
    if connector.config.visits is not None:
        _fit_fields(connector, "visits", connector.config.visits)


def _fit_fields(connector: VeevaConnector, entity: str, mapping: ObjectMapping) -> None:
    """Replace default fields this Vault lacks with a clear match, or leave them out."""
    meta = connector.describe(mapping.object_name)
    before = dict(mapping.fields)
    left_out: list[str] = []
    for name in adapt_mapping(mapping, meta):
        found = confident_field(entity, before[name], meta, mapping)
        if found is None:
            left_out.append(name)
            continue
        mapping.fields[found] = before[name]
        print_progress(f"Using {found} instead of {name}, which this Vault does not have.")
    if left_out:
        print_progress(f"Left out, because this Vault cannot accept them: {', '.join(left_out)}")


# --- inspect and map -------------------------------------------------------------------------


@contextmanager
def _any_vault(
    sdk: ImednetSDK, study_key: str, options: argparse.Namespace
) -> Iterator[tuple[VeevaClient, VeevaStudyConfig | None]]:
    """Connect using the Study's mapping, or using the address flags before there is one."""
    if options.vault_dns and options.vault_id and not is_simulation_mode_active(sdk):
        path = _config_path(sdk, study_key, options)
        host = validate_host(options.vault_dns)
        config = load_config(path) if path.exists() else None
        if config is not None and (config.vault_dns, config.vault_id) != (host, options.vault_id):
            config = None
        creds = _credentials(options, sdk=sdk, host=host, vault_id=options.vault_id)
        client = VeevaClient(host, options.vault_id, creds)
        try:
            with cli_secret_context(*client.active_secrets()), client:
                yield client, config
        finally:
            _record_secrets(options, *client.active_secrets())
        return
    with _connector(sdk, study_key, options) as connector:
        yield connector.client, connector.config


def _inspect(sdk: ImednetSDK, study_key: str, options: argparse.Namespace) -> None:
    if bool(options.vault_dns) != bool(options.vault_id):
        raise ConfigurationError("Pass --vault-dns and --vault-id together.")
    wants_fields = bool(options.object or options.search or options.output)
    with _any_vault(sdk, study_key, options) as (client, config):
        catalog = client.objects()
        uses: dict[str, str | None] = dict(connector_objects(config, catalog))
        if options.all and not wants_fields:
            _show_catalog(catalog, uses, options)
            return
        if options.object:
            names = [resolve_object(catalog, text) for text in options.object]
            uses = {name: uses.get(name) for name in names}
        elif options.all:
            uses = {o.name: uses.get(o.name) for o in catalog if o.active}
        setup = inspect_vault(
            client, uses, on_object=lambda name: print_progress(f"Reading {name}")
        )
    for note in setup.notes:
        print_progress(note)
    for name, reason in setup.missing.items():
        print_progress(f"Not available: {name}: {reason}")
    if wants_fields:
        _show_fields(setup, config, options)
    elif resolve_output_format(options.output_format) == "json":
        emit_json([object_row(item) for item in setup.objects], "veeva_objects")
    else:
        print_objects(setup.objects)
        _say(f"This Vault has {len(catalog)} objects. List them with --all.")
        _say("See an object's fields: --object NAME. Find a field: --search TEXT.")


def _show_catalog(
    catalog: list[ObjectSummary], uses: dict[str, str | None], options: argparse.Namespace
) -> None:
    rows = [
        {
            "object": item.name,
            "label": item.label,
            "active": item.active,
            "custom": item.custom,
            "use": uses.get(item.name),
        }
        for item in catalog
    ]
    if resolve_output_format(options.output_format) == "json":
        emit_json(rows, "veeva_objects")
    else:
        display_list(rows, "Vault objects", interactive=False, output_format="table")


def _show_fields(
    setup: VaultSetup, config: VeevaStudyConfig | None, options: argparse.Namespace
) -> None:
    rows = [row for item in setup.objects for row in field_rows(item, config)]
    if options.search:
        rows = [row for row in rows if matches_search(row, options.search)]
    if options.output:
        path = Path(options.output).expanduser().resolve()
        save_fields(rows, path)
        print_progress(f"Saved {len(rows)} fields to {path}")
    if resolve_output_format(options.output_format) == "json":
        emit_json(rows, "veeva_fields")
    elif not options.output:
        print_fields(rows, show_object=len(setup.objects) > 1)


def _map(sdk: ImednetSDK, study_key: str, options: argparse.Namespace) -> None:
    as_json = resolve_output_format(options.output_format) == "json"
    if options.edit and (as_json or not _can_prompt(options)):
        raise ConfigurationError(
            "--edit asks questions, so it needs a terminal. Use --set instead."
        )
    source = _fetch(sdk, study_key, options)
    with _connector(sdk, study_key, options, source) as connector:
        editor = MappingEditor(connector, source)
        changed = 0
        for text in options.remove or ():
            editor.remove(text)
            changed += 1
        for text in options.set or ():
            editor.assign(text)
            changed += 1
        for text in options.constant or ():
            editor.assign_constant(text)
            changed += 1
        if options.edit:
            items = [item for item in editor.review() if options.all or item.needs_attention]
            if not items:
                _say("Everything is matched. Add --all to go through every item.")
            changed += ask_for_matches(editor, items, prompt_input)
        review = editor.review()
    if as_json:
        emit_json([item_row(item) for item in review], "veeva_mapping")
    else:
        print_review(review, show_all=options.all)
    if changed:
        _save_mapping(sdk, study_key, options, connector.config)
    elif not as_json and any(item.needs_attention for item in review):
        _say(f"Choose matches: imednet veeva map {study_key} --edit")


def _save_mapping(
    sdk: ImednetSDK, study_key: str, options: argparse.Namespace, config: VeevaStudyConfig
) -> None:
    if is_simulation_mode_active(sdk):
        print_progress("Simulation: the changes were not saved.")
        return
    path = _config_path(sdk, study_key, options)
    if options.edit and not prompt_confirm(f"Save the changes to {path}?"):
        print_progress("Nothing was saved.")
        return
    save_config(config, path)
    print_progress(f"Saved {path}. Next: imednet veeva check {study_key}")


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
        options._veeva_secrets = set()  # noqa: SLF001
        try:
            command(sdk, study_key, options)
        except ConfigurationError as exc:
            secrets_bag = tuple(getattr(options, "_veeva_secrets", ()))
            with cli_secret_context(*secrets_bag):
                print_error(f"Configuration Error: {redact_cli_secrets(str(exc), sdk=sdk)}")
            sys.exit(1)
        except ImednetError as exc:
            secrets_bag = tuple(getattr(options, "_veeva_secrets", ()))
            with cli_secret_context(*secrets_bag):
                print_error(f"Error: {redact_cli_secrets(str(exc), sdk=sdk)}")
            sys.exit(1)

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
    setup_auth_parser(commands)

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
    setup.add_argument(
        "--subject-object", help="Vault object for Subjects (default: found automatically)."
    )
    setup.add_argument(
        "--visit-object", help="Vault object for Visits (default: found automatically)."
    )
    setup.add_argument("--replace", action="store_true", help="Replace an existing mapping file.")

    inspect = _add_command(
        commands, "inspect", "Show how the Vault is set up. Read-only.", _inspect
    )
    inspect.add_argument(
        "--object", action="append", metavar="NAME", help="Show an object's fields. Repeatable."
    )
    inspect.add_argument(
        "--search", metavar="TEXT", help="Find fields by name, label, help text or choice."
    )
    inspect.add_argument(
        "--all", action="store_true", help="Cover every object, not only the ones used."
    )
    inspect.add_argument("--output", metavar="FILE", help="Save the fields as a CSV file.")
    inspect.add_argument("--vault-dns", help="Look at this Vault, for example before setup.")
    inspect.add_argument("--vault-id", type=int, help="Numeric ID of that Vault.")

    mapping = _add_command(
        commands, "map", "Review the mapping, see suggestions and change it.", _map
    )
    mapping.add_argument("--edit", action="store_true", help="Answer questions to match items.")
    mapping.add_argument(
        "--set",
        action="append",
        metavar="SECTION.NAME=VALUE",
        help="Match one item, such as subjects.enrolled_date__v=enrollment_start_date.",
    )
    mapping.add_argument(
        "--constant",
        action="append",
        metavar="SECTION.FIELD=VALUE",
        help="Give a Vault field a fixed value on new records.",
    )
    mapping.add_argument(
        "--remove", action="append", metavar="SECTION.NAME", help="Remove one mapping entry."
    )
    mapping.add_argument(
        "--all", action="store_true", help="Also list matched Sites and intervals."
    )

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
