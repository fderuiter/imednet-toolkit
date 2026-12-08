"""Unit tests for CLI version flags, module entry points, global flag parity, and clean metavars."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest

import imednet
from imednet.cli import _build_scoped_parser, app, get_parser
from imednet.cli.utils.args import UniqueStoreAction, add_high_contrast
from imednet.spi import cli as spi_cli


def _collect_unique_leaf_subparsers(
    parser: argparse.ArgumentParser,
    path: tuple[str, ...] = (),
) -> list[tuple[tuple[str, ...], argparse.ArgumentParser]]:
    """Collect every unique leaf subparser along with its command path."""
    subparsers = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if not subparsers:
        return [(path, parser)]

    leaves: list[tuple[tuple[str, ...], argparse.ArgumentParser]] = []
    seen: set[int] = set()
    for sp in subparsers:
        for name, child in sp.choices.items():
            if id(child) in seen:
                continue
            seen.add(id(child))
            leaves.extend(_collect_unique_leaf_subparsers(child, (*path, name)))
    return leaves


def _sample_required_args(parser: argparse.ArgumentParser) -> list[str]:
    """Build minimal dummy arguments satisfying required options and positionals for *parser*."""
    tokens: list[str] = []
    for action in parser._actions:
        if isinstance(action, argparse._HelpAction):
            continue
        if action.option_strings:
            if action.required:
                tokens.append(action.option_strings[0])
                if action.choices:
                    tokens.append(str(next(iter(action.choices))))
                else:
                    tokens.append("DUMMY")
        else:
            nargs = action.nargs
            if nargs is None:
                tokens.append(str(next(iter(action.choices))) if action.choices else "DUMMY")
            elif isinstance(nargs, int) and nargs > 0:
                val = str(next(iter(action.choices))) if action.choices else "DUMMY"
                tokens.extend([val] * nargs)
            elif nargs == "+":
                tokens.append(str(next(iter(action.choices))) if action.choices else "DUMMY")
    return tokens


@pytest.mark.parametrize("flag", ["-V", "--version"])
def test_root_parser_and_app_version_flags(flag: str, capsys: pytest.CaptureFixture[str]) -> None:
    """Verify -V and --version print imednet.__version__ and exit 0."""
    parser = get_parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args([flag])
    assert exc_info.value.code == 0
    out, err = capsys.readouterr()
    assert imednet.__version__ in (out + err)

    with pytest.raises(SystemExit) as app_exc:
        app([flag])
    assert app_exc.value.code == 0
    app_out, app_err = capsys.readouterr()
    assert imednet.__version__ in (app_out + app_err)


@pytest.mark.parametrize(
    "cmd",
    [
        [sys.executable, "-m", "imednet", "--version"],
        [sys.executable, "-m", "imednet", "-V"],
        [sys.executable, "-m", "imednet.cli", "--version"],
        [sys.executable, "-m", "imednet.cli", "-V"],
    ],
)
def test_module_entrypoints_version_exit_zero(cmd: list[str]) -> None:
    """Verify `python -m imednet` and `python -m imednet.cli` print version and exit 0."""
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert imednet.__version__ in (proc.stdout + proc.stderr)


@pytest.mark.parametrize(
    "cmd",
    [
        [sys.executable, "-m", "imednet"],
        [sys.executable, "-m", "imednet.cli"],
    ],
)
def test_module_entrypoints_no_args_exit_zero(cmd: list[str]) -> None:
    """Verify `python -m imednet` and `python -m imednet.cli` with no args print help and exit 0."""
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert "iMednet SDK Command Line Interface" in proc.stdout


def test_spi_exports_add_high_contrast_and_idempotency() -> None:
    """Verify add_high_contrast is exported from SPI and skips duplicate registration."""
    assert "add_high_contrast" in spi_cli.__all__
    assert spi_cli.add_high_contrast is add_high_contrast

    parser = argparse.ArgumentParser()
    add_high_contrast(parser, suppress_default=True)
    add_high_contrast(parser, suppress_default=False)  # must be skipped as duplicate
    action = parser._option_string_actions["--high-contrast"]
    assert action.default is argparse.SUPPRESS
    assert len([a for a in parser._actions if "--high-contrast" in a.option_strings]) == 1


def test_all_leaf_subcommands_accept_global_flags_in_get_parser_and_scoped_parser() -> None:
    """Verify every unique leaf subcommand accepts all 3 global flags with SUPPRESS defaults."""
    root = get_parser()
    leaves = _collect_unique_leaf_subparsers(root)
    assert len(leaves) >= 59

    global_flags = (
        ("--high-contrast", "high_contrast"),
        ("--no-interactive", "no_interactive"),
        ("--simulation", "simulation"),
    )

    for path, leaf in leaves:
        required = _sample_required_args(leaf)
        for flag, attr in global_flags:
            action = leaf._option_string_actions.get(flag)
            assert action is not None, f"Missing {flag} on {' '.join(path)}"
            assert action.default is argparse.SUPPRESS, (
                f"Expected SUPPRESS default for {flag} on {' '.join(path)}, got {action.default!r}"
            )

            argv_after = [*path, *required, flag]
            ns_get = root.parse_args(argv_after)
            assert getattr(ns_get, attr) is True, f"get_parser failed for {argv_after}"

            scoped = _build_scoped_parser(argv_after)
            ns_scoped = scoped.parse_args(argv_after)
            assert getattr(ns_scoped, attr) is True, f"scoped parser failed for {argv_after}"


@pytest.mark.parametrize(
    ("argv", "attr"),
    [
        (["--simulation", "datadict", "validate", "foo.json"], "simulation"),
        (["--no-interactive", "datadict", "validate", "foo.json"], "no_interactive"),
        (["--high-contrast", "datadict", "validate", "foo.json"], "high_contrast"),
        (["--simulation", "workflows", "state", "show"], "simulation"),
        (["--no-interactive", "workflows", "state", "show"], "no_interactive"),
        (["--high-contrast", "studies", "list"], "high_contrast"),
    ],
)
def test_global_flags_before_subcommand_not_overwritten_by_leaf_defaults(
    argv: list[str],
    attr: str,
) -> None:
    """Verify root-level global flags remain True and are never reset by leaf subparsers."""
    ns_get = get_parser().parse_args(argv)
    assert getattr(ns_get, attr) is True

    ns_scoped = _build_scoped_parser(argv).parse_args(argv)
    assert getattr(ns_scoped, attr) is True


def test_app_accepts_post_subcommand_global_flags_for_datadict_and_workflows_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify app() applies environment flags when global flags appear after leaf subcommands."""
    captured: dict[str, str | None] = {}

    def _fake_handle_validate(args: argparse.Namespace) -> None:
        captured["high_contrast"] = os.environ.get("IMEDNET_HIGH_CONTRAST")
        captured["no_interactive"] = os.environ.get("IMEDNET_NON_INTERACTIVE")
        captured["simulation"] = os.environ.get("IMEDNET_SIMULATION_MODE")
        assert args.high_contrast is True
        assert args.no_interactive is True
        assert args.simulation is True

    monkeypatch.setattr("imednet.cli.datadict._handle_validate", _fake_handle_validate)
    app(
        [
            "datadict",
            "validate",
            "schema.json",
            "--high-contrast",
            "--no-interactive",
            "--simulation",
        ]
    )
    assert captured == {"high_contrast": "1", "no_interactive": "1", "simulation": "1"}


def test_tui_preserves_high_contrast_without_pre_dispatch_env_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify tui --high-contrast passes high_contrast=True without mutating os.environ first."""
    monkeypatch.delenv("IMEDNET_HIGH_CONTRAST", raising=False)
    with (
        patch("imednet_tui.cli.is_interactive_terminal", return_value=True),
        patch("imednet_tui.app.run_tui") as mock_run_tui,
        patch("imednet.cli.utils.context.get_sdk") as mock_get_sdk,
    ):
        mock_sdk = MagicMock()
        mock_get_sdk.return_value = mock_sdk

        app(["--high-contrast", "tui"])
        mock_run_tui.assert_called_once_with(mock_sdk, force=False, high_contrast=True)
        assert "IMEDNET_HIGH_CONTRAST" not in os.environ


def test_no_leaf_subcommand_help_leaks_flag_metavars() -> None:
    """Verify zero leaf subcommands display *_FLAG metavars and clean metavars appear instead."""
    root = get_parser()
    leaves = _collect_unique_leaf_subparsers(root)
    assert len(leaves) >= 59

    flag_metavar_re = re.compile(r"\b[A-Z0-9_]+_FLAG\b")
    help_by_path: dict[tuple[str, ...], str] = {}
    for path, leaf in leaves:
        help_text = leaf.format_help()
        help_by_path[path] = help_text
        matches = flag_metavar_re.findall(help_text)
        assert not matches, f"Found leaked *_FLAG metavar(s) {matches} in {' '.join(path)} --help"

    assert "STUDY_KEY" in help_by_path[("subjects", "list")]
    assert "STUDY_KEY" in help_by_path[("subject-data",)]
    assert "SUBJECT_KEY" in help_by_path[("subject-data",)]
    assert "ITEM_ID" in help_by_path[("workflows", "triage", "assign")]
    assert "ASSIGNEE" in help_by_path[("workflows", "triage", "assign")]
    assert "ITEM_ID" in help_by_path[("workflows", "triage", "annotate")]
    assert "COMMENT" in help_by_path[("workflows", "triage", "annotate")]
    assert "ITEM_ID" in help_by_path[("workflows", "triage", "resolve")]
    assert "ITEM_ID" in help_by_path[("workflows", "triage", "history")]


def test_unique_store_action_auto_metavar_for_flag_dest() -> None:
    """Verify UniqueStoreAction strips trailing _flag for default metavar and keeps explicit overrides."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--custom-id", dest="custom_id_flag", action=UniqueStoreAction)
    parser.add_argument(
        "--explicit",
        dest="explicit_flag",
        metavar="MY_VALUE",
        action=UniqueStoreAction,
    )
    help_text = parser.format_help()
    assert "CUSTOM_ID" in help_text
    assert "CUSTOM_ID_FLAG" not in help_text
    assert "MY_VALUE" in help_text
    assert "EXPLICIT_FLAG" not in help_text
