"""Unit tests for CLI .env preloading, IMEDNET_STUDY_KEY defaults, CSV output, wizard guards, and docs gates."""

from __future__ import annotations

import argparse
import csv
import io
import os
import subprocess
from pathlib import Path

import pytest
from scripts.validate_docs import check_examples_index_parity

from imednet.cli import app
from imednet.cli.utils.args import (
    add_output_format,
    add_study_key_args,
    resolve_hybrid_study_and_key,
    resolve_output_format,
    resolve_study_key,
)
from imednet.cli.utils.output import display_list
from imednet.cli.utils.terminal import (
    OUTPUT_FORMAT_ENV,
    is_csv_output_mode,
    is_machine_output_mode,
    supports_ansi_color,
    supports_fullscreen_ui,
    supports_live_status,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_resolve_study_key_uses_env_and_preserves_precedence_and_conflicts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """IMEDNET_STUDY_KEY acts as fallback while explicit args override and conflicts exit 2."""
    parser = argparse.ArgumentParser()
    add_study_key_args(parser)

    monkeypatch.setenv("IMEDNET_STUDY_KEY", "DEMO-STUDY")
    ns_empty = parser.parse_args([])
    assert resolve_study_key(parser, ns_empty, required=True) == "DEMO-STUDY"

    ns_pos = parser.parse_args(["EXPLICIT-POS"])
    assert resolve_study_key(parser, ns_pos, required=True) == "EXPLICIT-POS"

    ns_flag = parser.parse_args(["--study-key", "EXPLICIT-FLAG"])
    assert resolve_study_key(parser, ns_flag, required=True) == "EXPLICIT-FLAG"

    ns_conflict = parser.parse_args(["--study-key", "A", "B"])
    with pytest.raises(SystemExit) as exc:
        resolve_study_key(parser, ns_conflict, required=True)
    assert exc.value.code == 2


def test_resolve_hybrid_study_and_key_uses_env_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """resolve_hybrid_study_and_key falls back to IMEDNET_STUDY_KEY when omitted."""
    parser = argparse.ArgumentParser()
    add_study_key_args(parser)
    parser.add_argument("--subject-key", dest="subject_key_flag", default=None)
    parser.add_argument("subject_key", nargs="?", default=None)

    monkeypatch.setenv("IMEDNET_STUDY_KEY", "DEMO-STUDY")

    # 1. Single positional argument becomes subject_key when IMEDNET_STUDY_KEY is set
    ns_single = parser.parse_args(["SUBJ-01"])
    assert resolve_hybrid_study_and_key(parser, ns_single) == ("DEMO-STUDY", "SUBJ-01")

    # 2. --subject-key flag with omitted study_key
    ns_flag = parser.parse_args(["--subject-key", "SUBJ-02"])
    assert resolve_hybrid_study_and_key(parser, ns_flag) == ("DEMO-STUDY", "SUBJ-02")

    # 3. Explicit positional study_key + subject_key overrides env
    ns_explicit = parser.parse_args(["OTHER-STUDY", "SUBJ-03"])
    assert resolve_hybrid_study_and_key(parser, ns_explicit) == ("OTHER-STUDY", "SUBJ-03")


def test_resolve_output_format_respects_allow_csv(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-tabular commands ignore IMEDNET_CLI_OUTPUT_FORMAT=csv while tabular commands honor it."""
    monkeypatch.setenv(OUTPUT_FORMAT_ENV, "csv")
    assert resolve_output_format(None, default="table", allow_csv=False) == "table"
    assert resolve_output_format(None, default="text", allow_csv=False) == "text"
    assert resolve_output_format(None, default="table", allow_csv=True) == "csv"

    tabular_parser = argparse.ArgumentParser()
    add_output_format(tabular_parser, allow_csv=True)
    assert tabular_parser.parse_args(["--format", "csv"]).output_format == "csv"

    non_tabular_parser = argparse.ArgumentParser()
    add_output_format(non_tabular_parser, allow_csv=False)
    with pytest.raises(SystemExit) as exc:
        non_tabular_parser.parse_args(["--format", "csv"])
    assert exc.value.code == 2


def test_terminal_suppresses_ui_and_ansi_in_csv_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """CSV output mode disables ANSI colors, spinners, and interactive fullscreen UI."""
    monkeypatch.setenv(OUTPUT_FORMAT_ENV, "csv")
    assert is_csv_output_mode() is True
    assert is_machine_output_mode() is True
    assert supports_fullscreen_ui() is False
    assert supports_live_status() is False
    assert supports_ansi_color() is False


def test_display_list_csv_applies_phi_masking_and_formula_sanitization(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """display_list(..., output_format='csv') writes PHI-masked, formula-sanitized RFC 4180 CSV."""
    rows = [
        {
            "studyKey": "DEMO-STUDY",
            "subjectKey": "SUBJ-001",
            "patientName": "Alice",
            "formula": "=CMD|' /C calc'!A0",
        }
    ]
    display_list(rows, "records", output_format="csv")
    out = capsys.readouterr().out
    assert "\r\n" in out
    parsed = list(csv.DictReader(io.StringIO(out)))
    assert len(parsed) == 1
    assert parsed[0]["studyKey"] == "DEMO-STUDY"
    assert parsed[0]["patientName"] == "***MASKED***"
    assert parsed[0]["formula"].startswith("'")


def test_cli_preloads_dotenv_and_honors_study_key_and_csv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI preloads .env non-destructively for IMEDNET_STUDY_KEY and IMEDNET_CLI_OUTPUT_FORMAT=csv."""
    env_file = tmp_path / ".env"
    env_file.write_text(
        "IMEDNET_STUDY_KEY=DEMO-STUDY\nIMEDNET_CLI_OUTPUT_FORMAT=csv\nIMEDNET_SIMULATION_MODE=true\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    for key in (
        "IMEDNET_STUDY_KEY",
        "IMEDNET_CLI_OUTPUT_FORMAT",
        "IMEDNET_SIMULATION_MODE",
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
    ):
        monkeypatch.delenv(key, raising=False)

    app(["studies", "list"])
    studies_out = capsys.readouterr().out
    studies_rows = list(csv.DictReader(io.StringIO(studies_out)))
    assert len(studies_rows) >= 1
    assert "studyKey" in studies_rows[0]

    # records list omits study_key and picks up DEMO-STUDY from .env
    app(["records", "list", "--format", "csv"])
    rec_out = capsys.readouterr().out
    rec_rows = list(csv.DictReader(io.StringIO(rec_out)))
    assert len(rec_rows) >= 1

    # subjects list omits study_key and picks up DEMO-STUDY from .env
    app(["subjects", "list", "--format", "csv"])
    subj_out = capsys.readouterr().out
    subj_rows = list(csv.DictReader(io.StringIO(subj_out)))
    assert len(subj_rows) >= 1

    # export csv omits study_key and picks up DEMO-STUDY from .env
    export_dest = tmp_path / "exported.csv"
    app(["export", "csv", str(export_dest)])
    assert export_dest.is_file()


def test_setup_wizard_exits_nonzero_on_closed_stdin_without_writing_env(tmp_path: Path) -> None:
    """setup-imednet-env.sh exits 1 with TTY error on </dev/null and does not create .env."""
    wizard = REPO_ROOT / "scripts" / "wizards" / "setup-imednet-env.sh"
    env_target = tmp_path / ".env"
    env = dict(os.environ)
    env["ENV_FILE"] = str(env_target)
    env.pop("IMEDNET_NON_INTERACTIVE", None)

    result = subprocess.run(
        ["bash", str(wizard)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        check=False,
    )
    assert result.returncode == 1
    assert "TTY" in result.stderr
    assert not env_target.exists()


def test_setup_wizard_exits_nonzero_when_non_interactive_env_set(tmp_path: Path) -> None:
    """setup-imednet-env.sh exits 1 when IMEDNET_NON_INTERACTIVE=1 without writing .env."""
    wizard = REPO_ROOT / "scripts" / "wizards" / "setup-imednet-env.sh"
    env_target = tmp_path / ".env"
    env = dict(os.environ)
    env["ENV_FILE"] = str(env_target)
    env["IMEDNET_NON_INTERACTIVE"] = "1"

    result = subprocess.run(
        ["bash", str(wizard)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        check=False,
    )
    assert result.returncode == 1
    assert "IMEDNET_NON_INTERACTIVE" in result.stderr
    assert not env_target.exists()


def test_check_examples_index_parity_rejects_missing_extra_and_bare_export(tmp_path: Path) -> None:
    """validate_docs.check_examples_index_parity rejects omitted extras and bare export lines."""
    ex_dir = tmp_path / "examples"
    wrappers_dir = tmp_path / "docs" / "tutorials" / "examples"
    ex_dir.mkdir(parents=True)
    wrappers_dir.mkdir(parents=True)

    (ex_dir / "needs_workflows.py").write_text(
        "from imednet_workflows.study_structure import get_study_structure\n",
        encoding="utf-8",
    )
    (wrappers_dir / "index.rst").write_text(
        "Examples\n========\n\n.. toctree::\n   :maxdepth: 1\n\n   needs_workflows\n",
        encoding="utf-8",
    )

    # 1. Missing prerequisite package fails
    (wrappers_dir / "needs_workflows.rst").write_text(
        "Needs Workflows\n===============\n\nPrerequisites\n-------------\n\n* ``imednet``\n\n"
        ".. literalinclude:: /../examples/needs_workflows.py\n   :language: python\n",
        encoding="utf-8",
    )
    assert check_examples_index_parity(tmp_path) is True

    # 2. Bare export IMEDNET_API_KEY fails even when prerequisite is present
    (wrappers_dir / "needs_workflows.rst").write_text(
        "Needs Workflows\n===============\n\nPrerequisites\n-------------\n\n"
        "* ``imednet-workflows``\n\n.. code-block:: bash\n\n   export IMEDNET_API_KEY\n\n"
        ".. literalinclude:: /../examples/needs_workflows.py\n   :language: python\n",
        encoding="utf-8",
    )
    assert check_examples_index_parity(tmp_path) is True

    # 3. Both fixed passes
    (wrappers_dir / "needs_workflows.rst").write_text(
        "Needs Workflows\n===============\n\nPrerequisites\n-------------\n\n"
        "* ``imednet-workflows``\n\n.. code-block:: bash\n\n"
        '   export IMEDNET_API_KEY="your_api_key"\n\n'  # pragma: allowlist secret
        ".. literalinclude:: /../examples/needs_workflows.py\n   :language: python\n",
        encoding="utf-8",
    )
    assert check_examples_index_parity(tmp_path) is False
