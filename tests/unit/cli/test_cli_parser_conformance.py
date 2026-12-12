"""Parser conformance and behavioral tests for unified CLI filters, flags, and help sorting."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from imednet.cli import _build_scoped_parser, app, get_parser
from imednet.cli.export import _extract_streaming_kwargs
from imednet.utils.filters import validate_record_filter


def _walk_parsers(
    parser: argparse.ArgumentParser,
    path: tuple[str, ...] = (),
) -> list[tuple[tuple[str, ...], argparse.ArgumentParser]]:
    """Return every parser in the tree alongside its command path."""
    results: list[tuple[tuple[str, ...], argparse.ArgumentParser]] = [(path, parser)]
    seen: set[int] = set()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                if id(child) in seen:
                    continue
                seen.add(id(child))
                results.extend(_walk_parsers(child, (*path, name)))
    return results


def _get_top_level_subparser_action(
    parser: argparse.ArgumentParser,
) -> argparse._SubParsersAction[argparse.ArgumentParser]:
    """Return the root subparsers action."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action
    raise AssertionError("Root parser is missing a _SubParsersAction")


def test_all_record_data_filter_options_use_append_action() -> None:
    """Every --record-data-filter option across core and plugins must use _AppendAction."""
    root = get_parser()
    found_paths: list[tuple[str, ...]] = []
    for path, subparser in _walk_parsers(root):
        action = subparser._option_string_actions.get("--record-data-filter")
        if action is not None:
            found_paths.append(path)
            assert isinstance(action, argparse._AppendAction), (
                f"Expected _AppendAction for --record-data-filter on {' '.join(path)}, "
                f"got {type(action).__name__}"
            )
    # 1 (records list) + 11 (export subcommands) + 1 (workflows extract-records) = 13
    assert len(found_paths) >= 13
    assert ("records", "list") in found_paths
    assert ("workflows", "extract-records") in found_paths
    export_rdf_paths = [p for p in found_paths if len(p) == 2 and p[0] == "export"]
    assert len(export_rdf_paths) == 11


def test_all_export_subcommands_support_short_f_filter_alias() -> None:
    """Every export subcommand --filter option must include -f and use _AppendAction."""
    root = get_parser()
    top_sub = _get_top_level_subparser_action(root)
    export_parser = top_sub.choices["export"]
    export_sub = _get_top_level_subparser_action(export_parser)

    unique_export_parsers = {id(p) for p in export_sub.choices.values()}
    assert len(unique_export_parsers) == 11
    for cmd_name, subparser in export_sub.choices.items():
        filter_action = subparser._option_string_actions.get("--filter")
        assert filter_action is not None, f"export {cmd_name} is missing --filter"
        assert "-f" in filter_action.option_strings, (
            f"export {cmd_name} --filter is missing short alias -f"
        )
        assert isinstance(filter_action, argparse._AppendAction), (
            f"export {cmd_name} --filter must use _AppendAction"
        )


def test_top_level_subcommands_sorted_alphabetically_and_lazy() -> None:
    """Top-level subcommands must be sorted alphabetically in get_parser and scoped --help."""
    root = get_parser()
    top_sub = _get_top_level_subparser_action(root)
    choice_names = list(top_sub.choices.keys())
    help_names = [action.dest for action in top_sub._choices_actions]

    assert len(choice_names) >= 18
    assert choice_names == sorted(choice_names)
    assert help_names == sorted(help_names)
    assert choice_names == help_names

    # Verify root -V/--version remains registered
    assert "-V" in root._option_string_actions
    assert "--version" in root._option_string_actions

    # Scoped --help parser is also sorted alphabetically
    scoped = _build_scoped_parser(["--help"])
    scoped_sub = _get_top_level_subparser_action(scoped)
    scoped_names = list(scoped_sub.choices.keys())
    assert scoped_names == sorted(scoped_names)
    assert scoped_names == choice_names

    # Verify lazy loading in a clean Python subprocess (no eager plugin imports on --help)
    probe = (
        "import sys; from imednet.cli import _build_scoped_parser; "
        "p = _build_scoped_parser(['--help']); "
        "loaded = [m for m in ('imednet_workflows', 'imednet_tui') if m in sys.modules]; "
        "print(loaded)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == "[]"


def test_legacy_short_f_commands_keep_alias_and_prefer_long_flag() -> None:
    """Commands binding -f to --file or --force keep -f and mark long flags as preferred."""
    root = get_parser()
    parsers = dict(_walk_parsers(root))

    expected_long_flags = {
        ("records", "create"): "--file",
        ("records", "update"): "--file",
        ("subjects", "register"): "--file",
        ("workflows", "state", "set"): "--force",
        ("workflows", "state", "reset"): "--force",
    }
    for path, long_flag in expected_long_flags.items():
        subparser = parsers[path]
        action = subparser._option_string_actions.get("-f")
        assert action is not None, f"Missing backwards-compatible -f on {' '.join(path)}"
        assert long_flag in action.option_strings
        assert action.help is not None
        assert f"Prefer {long_flag} over -f" in action.help


def test_datadict_format_choices_and_file_only_output() -> None:
    """datadict validate/diff accept table alias and keep pure file-path -o/--output."""
    root = get_parser()
    parsers = dict(_walk_parsers(root))

    val_format = parsers[("datadict", "validate")]._option_string_actions["--format"]
    assert list(val_format.choices or ()) == ["text", "table", "json"]

    diff_format = parsers[("datadict", "diff")]._option_string_actions["--format"]
    assert list(diff_format.choices or ()) == ["text", "table", "json", "md"]

    for subcmd in ("from-csv", "from-odm", "to-odm", "from-redcap", "from-api", "schema"):
        out_action = parsers[("datadict", subcmd)]._option_string_actions["--output"]
        assert "-o" in out_action.option_strings
        assert "deprecated" not in (out_action.help or "").lower()


def test_repeated_record_data_filter_and_shorthand_across_records_export_and_workflows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated --record-data-filter and single '=' work across records list, export, and workflows."""
    # 1. records list
    mock_sdk = MagicMock()
    mock_sdk.records.list.return_value = []
    monkeypatch.setenv("IMEDNET_API_KEY", "dummy-api")  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "dummy-sec")  # pragma: allowlist secret
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", MagicMock(return_value=mock_sdk))

    app(
        [
            "records",
            "list",
            "STUDY1",
            "--record-data-filter",
            "AESER=Serious",
            "--record-data-filter",
            "AGE>=18",
            "--format",
            "json",
        ]
    )
    mock_sdk.records.list.assert_called_once_with(
        "STUDY1",
        record_data_filter="AESER==Serious;AGE>=18",
    )

    # 2. export subcommands (-f parity and repeated --record-data-filter)
    root = get_parser()
    ns_short = root.parse_args(
        [
            "export",
            "csv",
            "STUDY1",
            "out.csv",
            "-f",
            "form_key=DEMO",
            "--record-data-filter",
            "AESER=Serious",
            "--record-data-filter",
            "AGE>=18",
        ]
    )
    ns_long = root.parse_args(
        [
            "export",
            "csv",
            "STUDY1",
            "out.csv",
            "--filter",
            "form_key=DEMO",
            "--record-data-filter",
            "AESER=Serious",
            "--record-data-filter",
            "AGE>=18",
        ]
    )
    assert ns_short.filters == ns_long.filters == ["form_key=DEMO"]
    opts = _extract_streaming_kwargs(ns_short)
    assert opts["record_filter"] == {"form_key": "DEMO"}
    assert opts["record_data_filter"] == "AESER==Serious;AGE>=18"

    # 3. workflows extract-records
    wf_mock = MagicMock()
    wf_mock.extract_records_by_criteria.return_value = []
    monkeypatch.setattr("imednet_workflows.cli.DataExtractionWorkflow", lambda _sdk: wf_mock)
    app(
        [
            "workflows",
            "extract-records",
            "STUDY1",
            "--record-data-filter",
            "AESER=Serious",
            "--record-data-filter",
            "AGE>=18",
            "--format",
            "json",
        ]
    )
    wf_mock.extract_records_by_criteria.assert_called_once_with(
        study_key="STUDY1",
        record_filter=None,
        subject_filter=None,
        visit_filter=None,
        record_data_filter="AESER==Serious;AGE>=18",
    )

    # SDK validate_record_filter remains strict
    with pytest.raises(ValueError, match="Invalid filter operator '='"):
        validate_record_filter("AESER=Serious")


@pytest.mark.parametrize(
    "argv",
    [
        [
            "records",
            "list",
            "STUDY1",
            "--record-data-filter",
            "none",
            "--record-data-filter",
            "AGE>=18",
        ],
        [
            "workflows",
            "extract-records",
            "STUDY1",
            "--record-data-filter",
            "none",
            "--record-data-filter",
            "AGE>=18",
        ],
    ],
)
def test_mixing_none_with_other_record_data_filter_exits_one(
    argv: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Mixing literal 'none' with other --record-data-filter clauses exits 1 with clear stderr."""
    with pytest.raises(SystemExit) as exc_info:
        app(argv)
    assert exc_info.value.code == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert "cannot combine 'none'" in err


def test_datadict_validate_and_diff_table_alias_matches_text(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--format table on datadict validate and diff matches --format text output."""
    dd1 = tmp_path / "dd1.json"
    dd2 = tmp_path / "dd2.json"
    base = {
        "metadata": {"schemaVersion": "1.0.0"},
        "forms": [{"formKey": "DM", "formName": "Demographics", "variables": []}],
        "unassignedBusinessLogic": [],
    }
    updated = {
        "metadata": {"schemaVersion": "1.0.0"},
        "forms": [{"formKey": "DM", "formName": "Demographics Updated", "variables": []}],
        "unassignedBusinessLogic": [],
    }
    dd1.write_text(json.dumps(base), encoding="utf-8")
    dd2.write_text(json.dumps(updated), encoding="utf-8")

    app(["datadict", "validate", str(dd1), "--format", "text"])
    val_text = capsys.readouterr().out
    app(["datadict", "validate", str(dd1), "--format", "table"])
    val_table = capsys.readouterr().out
    assert val_table == val_text
    assert "Validation passed" in val_table

    app(["datadict", "diff", str(dd1), str(dd2), "--format", "text"])
    diff_text = capsys.readouterr().out
    app(["datadict", "diff", str(dd1), str(dd2), "--format", "table"])
    diff_table = capsys.readouterr().out
    assert diff_table == diff_text
    assert "Demographics" in diff_table


def test_output_format_token_deprecation_warnings_aligned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Bare format tokens on -o/--output emit aligned deprecation warnings across commands."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("IMEDNET_API_KEY", "dummy-api")  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "dummy-sec")  # pragma: allowlist secret
    mock_sdk = MagicMock()
    mock_sdk.record_revisions.list.return_value = []
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", MagicMock(return_value=mock_sdk))

    # record-revisions list -o json warns on bare format token
    app(["record-revisions", "list", "STUDY1", "-o", "json"])
    _, err_rr = capsys.readouterr()
    assert "is deprecated" in err_rr
    assert "record-revisions list" in err_rr
    assert (tmp_path / "record_revisions.json").exists()

    # record-revisions list -o explicit path does not warn
    explicit_path = tmp_path / "explicit.json"
    app(["record-revisions", "list", "STUDY1", "-o", str(explicit_path)])
    _, err_rr_path = capsys.readouterr()
    assert "is deprecated" not in err_rr_path
    assert explicit_path.exists()

    # workflows extract-audit-trail -o json warns on bare format token
    wf_mock = MagicMock()
    wf_mock.extract_audit_trail.return_value = []
    monkeypatch.setattr("imednet_workflows.cli.DataExtractionWorkflow", lambda _sdk: wf_mock)
    app(["workflows", "extract-audit-trail", "STUDY1", "-o", "json"])
    _, err_audit = capsys.readouterr()
    assert "is deprecated" in err_audit
    assert "workflows extract-audit-trail" in err_audit
    assert (tmp_path / "audit_trail.json").exists()
