"""Unit tests for ``imednet workflows queries`` and ``imednet workflows triage`` CLI commands."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from imednet import ImednetSDK, cli
from imednet.models.triage import TriageStatus
from imednet_workflows import cli as wf_cli
from imednet_workflows.query_management import QueryManagementWorkflow
from imednet_workflows.triage_store import TriageStore


def _run_wf_cli(
    capsys: pytest.CaptureFixture[str],
    args: list[str],
) -> tuple[int, str, str]:
    capsys.readouterr()
    exit_code = 0
    try:
        cli.app(args)
    except SystemExit as exc:
        exit_code = int(exc.code) if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    captured = capsys.readouterr()
    return exit_code, captured.out, captured.err


@pytest.fixture(autouse=True)
def _wf_cli_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    monkeypatch.setenv("IMEDNET_API_KEY", "test-key")  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "test-secret")  # pragma: allowlist secret
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("IMEDNET_TRIAGE_DB_PATH", raising=False)
    yield


def test_workflows_cli_registers_lazy_query_and_triage_attrs() -> None:
    """Verify QueryManagementWorkflow and TriageStore are registered in _LAZY_ATTRS."""
    assert wf_cli._LAZY_ATTRS["QueryManagementWorkflow"] == (
        "imednet_workflows.query_management",
        "QueryManagementWorkflow",
    )
    assert wf_cli._LAZY_ATTRS["TriageStore"] == (
        "imednet_workflows.triage_store",
        "TriageStore",
    )
    assert getattr(wf_cli, "QueryManagementWorkflow") is QueryManagementWorkflow
    assert getattr(wf_cli, "TriageStore") is TriageStore


def test_workflows_queries_counts_and_list_match_workflow_simulation(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify workflows queries counts and list match QueryManagementWorkflow in simulation mode."""
    sim_sdk = ImednetSDK(simulation_mode=True)
    expected_counts = QueryManagementWorkflow(sim_sdk).get_query_state_counts("DEMO-STUDY")  # type: ignore[arg-type]

    code, out, err = _run_wf_cli(
        capsys,
        ["workflows", "queries", "counts", "DEMO-STUDY", "--simulation", "--format", "json"],
    )
    assert code == 0, err
    payload = json.loads(out)
    assert payload["resource"] == "query_counts"
    counts_item = payload["items"][0]
    for status_name in ("OPEN", "ANSWERED", "CLOSED", "CANCELLED"):
        assert counts_item[status_name] == expected_counts[status_name]
    assert counts_item["OPEN"] == 2
    assert counts_item["total"] == 2

    code_tbl, out_tbl, err_tbl = _run_wf_cli(
        capsys,
        ["workflows", "queries", "counts", "DEMO-STUDY", "--simulation", "--no-interactive"],
    )
    assert code_tbl == 0, err_tbl
    assert "OPEN" in out_tbl

    code_list, out_list, err_list = _run_wf_cli(
        capsys,
        [
            "workflows",
            "queries",
            "list",
            "DEMO-STUDY",
            "--status",
            "OPEN",
            "--subject-key",
            "SUBJ-001",
            "--simulation",
            "--format",
            "json",
        ],
    )
    assert code_list == 0, err_list
    list_payload = json.loads(out_list)
    assert list_payload["count"] == 2
    assert {item["annotationId"] for item in list_payload["items"]} == {701, 702}

    # Verify status-only, unresolved-only, site-filtered, closed, and non-interactive table queries
    code_open, out_open, err_open = _run_wf_cli(
        capsys,
        [
            "workflows",
            "queries",
            "list",
            "DEMO-STUDY",
            "--status",
            "OPEN",
            "--simulation",
            "--format",
            "json",
        ],
    )
    assert code_open == 0, err_open
    assert json.loads(out_open)["count"] == 2

    code_unres, out_unres, err_unres = _run_wf_cli(
        capsys,
        [
            "workflows",
            "queries",
            "list",
            "DEMO-STUDY",
            "--unresolved",
            "--simulation",
            "--format",
            "json",
        ],
    )
    assert code_unres == 0, err_unres
    assert json.loads(out_unres)["count"] == 2

    code_site, out_site, err_site = _run_wf_cli(
        capsys,
        [
            "workflows",
            "queries",
            "list",
            "DEMO-STUDY",
            "--site-key",
            "North Site",
            "--subject-key",
            "SUBJ-001",
            "--simulation",
            "--format",
            "json",
        ],
    )
    assert code_site == 0, err_site
    assert json.loads(out_site)["count"] == 2

    code_closed, out_closed, err_closed = _run_wf_cli(
        capsys,
        [
            "workflows",
            "queries",
            "list",
            "DEMO-STUDY",
            "--status",
            "CLOSED",
            "--simulation",
            "--format",
            "json",
        ],
    )
    assert code_closed == 0, err_closed
    assert json.loads(out_closed)["count"] == 0

    code_q_tbl, out_q_tbl, err_q_tbl = _run_wf_cli(
        capsys,
        ["workflows", "queries", "list", "DEMO-STUDY", "--simulation", "--no-interactive"],
    )
    assert code_q_tbl == 0, err_q_tbl
    assert "701" in out_q_tbl


def test_workflows_triage_end_to_end_lifecycle_and_invalid_transitions(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify triage sync, list, counts, assign, resolve, history, PHI scrubbing, and exit code 1 on invalid transitions."""
    db_path = tmp_path / "queue" / "review.sqlite3"

    # 1. Sync unresolved queries into SQLite TriageStore
    code_sync, out_sync, err_sync = _run_wf_cli(
        capsys,
        [
            "workflows",
            "triage",
            "sync",
            "DEMO-STUDY",
            "--unresolved",
            "--db-path",
            str(db_path),
            "--simulation",
            "--format",
            "json",
        ],
    )
    assert code_sync == 0, err_sync
    sync_payload = json.loads(out_sync)
    assert sync_payload["count"] == 2
    assert {item["item_id"] for item in sync_payload["items"]} == {
        "DEMO-STUDY:701",
        "DEMO-STUDY:702",
    }

    if os.name == "posix":
        assert stat.S_IMODE(db_path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600

    # 2. Counts reflect 2 NEW items (both JSON and table output)
    code_counts, out_counts, err_counts = _run_wf_cli(
        capsys,
        [
            "workflows",
            "triage",
            "counts",
            "DEMO-STUDY",
            "--db-path",
            str(db_path),
            "--format",
            "json",
        ],
    )
    assert code_counts == 0, err_counts
    counts_item = json.loads(out_counts)["items"][0]
    assert counts_item["NEW"] == 2
    assert counts_item["UNDER_REVIEW"] == 0
    assert counts_item["RESOLVED"] == 0

    code_counts_tbl, out_counts_tbl, err_counts_tbl = _run_wf_cli(
        capsys,
        [
            "workflows",
            "triage",
            "counts",
            "DEMO-STUDY",
            "--db-path",
            str(db_path),
            "--no-interactive",
        ],
    )
    assert code_counts_tbl == 0, err_counts_tbl
    assert "NEW" in out_counts_tbl

    # 3. Assign item to cdm_reviewer_1 with a note containing PHI (SSN) that gets scrubbed
    code_assign, out_assign, err_assign = _run_wf_cli(
        capsys,
        [
            "workflows",
            "triage",
            "assign",
            "DEMO-STUDY:701",
            "cdm_reviewer_1",
            "--comment",
            "Checked patient_name=Jane_Doe ssn=123-45-6789 with site coordinator",
            "--db-path",
            str(db_path),
            "--format",
            "json",
        ],
    )
    assert code_assign == 0, err_assign
    assigned_item = json.loads(out_assign)["items"][0]
    assert assigned_item["assignee"] == "cdm_reviewer_1"
    assert "123-45-6789" not in json.dumps(assigned_item)

    store = TriageStore(db_path)
    persisted = store.get_triage_item("DEMO-STUDY:701")
    assert persisted is not None
    assert "123-45-6789" not in persisted.annotations[-1].comment

    # Hybrid --item-id flag + positional assignee on second item
    code_hybrid, out_hybrid, err_hybrid = _run_wf_cli(
        capsys,
        [
            "workflows",
            "triage",
            "assign",
            "--item-id",
            "DEMO-STUDY:702",
            "cdm_reviewer_2",
            "--db-path",
            str(db_path),
            "--format",
            "json",
        ],
    )
    assert code_hybrid == 0, err_hybrid
    assert json.loads(out_hybrid)["items"][0]["assignee"] == "cdm_reviewer_2"

    # 4. List filtered by assignee and status
    code_list, out_list, err_list = _run_wf_cli(
        capsys,
        [
            "workflows",
            "triage",
            "list",
            "DEMO-STUDY",
            "--status",
            "NEW",
            "--assignee",
            "cdm_reviewer_1",
            "--db-path",
            str(db_path),
            "--format",
            "json",
        ],
    )
    assert code_list == 0, err_list
    assert [it["item_id"] for it in json.loads(out_list)["items"]] == ["DEMO-STUDY:701"]

    code_list_tbl, out_list_tbl, err_list_tbl = _run_wf_cli(
        capsys,
        [
            "workflows",
            "triage",
            "list",
            "DEMO-STUDY",
            "--db-path",
            str(db_path),
            "--no-mask-phi",
            "--no-interactive",
        ],
    )
    assert code_list_tbl == 0, err_list_tbl
    assert "DEMO-STUDY:701" in out_list_tbl

    # 5. Transition NEW -> UNDER_REVIEW -> RESOLVED (including default actor fallback via --item-id)
    code_ur, _, err_ur = _run_wf_cli(
        capsys,
        [
            "workflows",
            "triage",
            "resolve",
            "--item-id",
            "DEMO-STUDY:701",
            "--status",
            "UNDER_REVIEW",
            "--comment",
            "Investigating with site",
            "--db-path",
            str(db_path),
            "--format",
            "json",
        ],
    )
    assert code_ur == 0, err_ur

    code_res, out_res, err_res = _run_wf_cli(
        capsys,
        [
            "workflows",
            "triage",
            "resolve",
            "DEMO-STUDY:701",
            "--user",
            "cdm_reviewer_1",
            "--comment",
            "Confirmed resolution for dob=1982-11-23 ssn=123-45-6789",
            "--db-path",
            str(db_path),
            "--format",
            "json",
        ],
    )
    assert code_res == 0, err_res
    resolved_item = json.loads(out_res)["items"][0]
    assert resolved_item["status"] == TriageStatus.RESOLVED.value
    assert "123-45-6789" not in json.dumps(resolved_item)

    # 6. Invalid transitions (RESOLVED -> NEW and RESOLVED -> RESOLVED) exit with code 1
    code_bad_new, _, err_bad_new = _run_wf_cli(
        capsys,
        [
            "workflows",
            "triage",
            "resolve",
            "DEMO-STUDY:701",
            "--user",
            "cdm_reviewer_1",
            "--status",
            "NEW",
            "--db-path",
            str(db_path),
        ],
    )
    assert code_bad_new == 1
    assert "Cannot transition triage status from RESOLVED to NEW" in err_bad_new

    code_bad_dup, _, err_bad_dup = _run_wf_cli(
        capsys,
        [
            "workflows",
            "triage",
            "resolve",
            "DEMO-STUDY:701",
            "--user",
            "cdm_reviewer_1",
            "--db-path",
            str(db_path),
        ],
    )
    assert code_bad_dup == 1
    assert "Cannot transition triage status from RESOLVED to RESOLVED" in err_bad_dup

    # 7. History outputs ordered transitions (both JSON and table output)
    code_hist, out_hist, err_hist = _run_wf_cli(
        capsys,
        [
            "workflows",
            "triage",
            "history",
            "DEMO-STUDY:701",
            "--db-path",
            str(db_path),
            "--format",
            "json",
        ],
    )
    assert code_hist == 0, err_hist
    hist_items = json.loads(out_hist)["items"]
    assert len(hist_items) == 2
    assert [(h["from_status"], h["to_status"]) for h in hist_items] == [
        ("NEW", "UNDER_REVIEW"),
        ("UNDER_REVIEW", "RESOLVED"),
    ]
    assert "123-45-6789" not in json.dumps(hist_items)

    code_hist_tbl, out_hist_tbl, err_hist_tbl = _run_wf_cli(
        capsys,
        [
            "workflows",
            "triage",
            "history",
            "--item-id",
            "DEMO-STUDY:701",
            "--db-path",
            str(db_path),
            "--no-interactive",
        ],
    )
    assert code_hist_tbl == 0, err_hist_tbl
    assert "UNDER_REVIEW" in out_hist_tbl


def test_workflows_triage_default_origin_partitioned_store_and_path_validation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify default origin-partitioned SQLite storage, validation errors, and path-segment checks."""
    code_sync, out_sync, err_sync = _run_wf_cli(
        capsys,
        ["workflows", "queries", "sync", "DEMO-STUDY", "--simulation", "--no-interactive"],
    )
    assert code_sync == 0, err_sync
    assert "DEMO-STUDY:701" in out_sync

    home_imednet = tmp_path / "home" / ".imednet"
    sqlite_files = list(home_imednet.rglob("triage.sqlite3"))
    assert len(sqlite_files) == 1
    if os.name == "posix":
        assert stat.S_IMODE(sqlite_files[0].parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(sqlite_files[0].stat().st_mode) == 0o600

    code_list, out_list, err_list = _run_wf_cli(
        capsys,
        ["workflows", "triage", "list", "DEMO-STUDY", "--format", "json"],
    )
    assert code_list == 0, err_list
    assert json.loads(out_list)["count"] == 2

    # Unknown item_id and empty severity/assignee/user validation errors exit with code 1
    for err_args in (
        ["workflows", "triage", "sync", "DEMO-STUDY", "--severity", "   ", "--simulation"],
        ["workflows", "triage", "assign", "DEMO-STUDY:701", "   "],
        ["workflows", "triage", "assign", "DEMO-STUDY:999999", "reviewer"],
        ["workflows", "triage", "resolve", "DEMO-STUDY:999999"],
        ["workflows", "triage", "resolve", "DEMO-STUDY:701", "--user", "   "],
        ["workflows", "triage", "history", "DEMO-STUDY:999999"],
    ):
        code_err, _, stderr_err = _run_wf_cli(capsys, err_args)
        assert code_err == 1, f"Expected exit 1 for {err_args}, got {code_err}"
        assert "Error:" in stderr_err

    # Invalid status choices exit with code 2
    for invalid_choice_args in (
        ["workflows", "queries", "list", "DEMO-STUDY", "--status", "BAD_STATUS", "--simulation"],
        ["workflows", "triage", "list", "DEMO-STUDY", "--status", "BAD_STATUS"],
        ["workflows", "triage", "assign"],
        ["workflows", "triage", "assign", "DEMO-STUDY:701"],
        [
            "workflows",
            "triage",
            "assign",
            "--item-id",
            "DEMO-STUDY:701",
            "DEMO-STUDY:702",
            "reviewer",
        ],
        [
            "workflows",
            "triage",
            "assign",
            "DEMO-STUDY:701",
            "rev_pos",
            "--assignee",
            "rev_flag",
        ],
    ):
        code_choice, _, stderr_choice = _run_wf_cli(capsys, invalid_choice_args)
        assert code_choice == 2, f"Expected exit 2 for {invalid_choice_args}, got {code_choice}"
        assert stderr_choice

    # Path traversal segments must fail with exit code 1 before creating new stores
    untouched_db = tmp_path / "never_created" / "triage.sqlite3"
    for bad_args in (
        ["workflows", "queries", "list", "   ", "--simulation"],
        ["workflows", "queries", "list", "../BAD", "--simulation"],
        ["workflows", "queries", "list", "DEMO-STUDY", "--subject-key", "SUB/../1", "--simulation"],
        ["workflows", "queries", "list", "DEMO-STUDY", "--site-key", "SITE/../1", "--simulation"],
        ["workflows", "triage", "list", "../BAD", "--db-path", str(untouched_db)],
        ["workflows", "triage", "assign", "   ", "reviewer", "--db-path", str(untouched_db)],
        ["workflows", "triage", "assign", "../BAD:701", "reviewer", "--db-path", str(untouched_db)],
        ["workflows", "triage", "resolve", "../BAD:701", "--db-path", str(untouched_db)],
        ["workflows", "triage", "history", "../BAD:701", "--db-path", str(untouched_db)],
    ):
        code_bad, _, err_bad = _run_wf_cli(capsys, bad_args)
        assert code_bad == 1, f"Expected exit 1 for {bad_args}, got {code_bad}"
        assert "Error:" in err_bad
    assert not untouched_db.exists()
