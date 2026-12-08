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
    assert counts_item["studyKey"] == "DEMO-STUDY"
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
    assert {item["itemId"] for item in sync_payload["items"]} == {
        "DEMO-STUDY:701",
        "DEMO-STUDY:702",
    }
    by_id = {item["itemId"]: item for item in sync_payload["items"]}
    assert by_id["DEMO-STUDY:701"]["studyKey"] == "DEMO-STUDY"
    assert by_id["DEMO-STUDY:701"]["subjectKey"] == "SUBJ-001"
    assert by_id["DEMO-STUDY:701"]["recordId"] == 601
    assert by_id["DEMO-STUDY:701"]["variable"] == "V_AGE"
    assert by_id["DEMO-STUDY:701"]["queryType"] == "record"
    assert "demographic" in by_id["DEMO-STUDY:701"]["description"].lower()
    assert by_id["DEMO-STUDY:701"]["annotations"][0]["annotationId"] == "comment-1"
    assert by_id["DEMO-STUDY:701"]["annotations"][0]["userId"] == "verifier"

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
    assert counts_item["studyKey"] == "DEMO-STUDY"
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
    assert [it["itemId"] for it in json.loads(out_list)["items"]] == ["DEMO-STUDY:701"]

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
    assert "SUBJ-001" in out_list_tbl
    assert "601" in out_list_tbl
    assert "V_AGE" in out_list_tbl
    assert "Please verify demographic details." in out_list_tbl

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
    assert [(h["fromStatus"], h["toStatus"]) for h in hist_items] == [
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
    sim_db = home_imednet / "simulation" / "triage.sqlite3"
    assert sim_db.is_file()
    assert not (home_imednet / "edc.prod.imednetapi.com").exists()
    if os.name == "posix":
        assert stat.S_IMODE(sim_db.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(sim_db.stat().st_mode) == 0o600

    # Live triage list does not see simulation items; --simulation sees them
    code_live_list, out_live_list, err_live_list = _run_wf_cli(
        capsys,
        ["workflows", "triage", "list", "DEMO-STUDY", "--format", "json"],
    )
    assert code_live_list == 0, err_live_list
    assert json.loads(out_live_list)["count"] == 0

    code_list, out_list, err_list = _run_wf_cli(
        capsys,
        ["workflows", "triage", "list", "DEMO-STUDY", "--simulation", "--format", "json"],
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

    # Path traversal study_key and blank/control-character scalars fail with exit code 1 before creating new stores
    untouched_db = tmp_path / "never_created" / "triage.sqlite3"
    for bad_args in (
        ["workflows", "queries", "list", "   ", "--simulation"],
        ["workflows", "queries", "list", "../BAD", "--simulation"],
        ["workflows", "queries", "list", "DEMO-STUDY", "--subject-key", "   ", "--simulation"],
        ["workflows", "queries", "list", "DEMO-STUDY", "--subject-key", "SUB\x001", "--simulation"],
        ["workflows", "queries", "list", "DEMO-STUDY", "--site-key", "   ", "--simulation"],
        ["workflows", "queries", "list", "DEMO-STUDY", "--site-key", "SITE\n1", "--simulation"],
        ["workflows", "triage", "list", "../BAD", "--db-path", str(untouched_db)],
        ["workflows", "triage", "assign", "   ", "reviewer", "--db-path", str(untouched_db)],
        ["workflows", "triage", "assign", "BAD\x00701", "reviewer", "--db-path", str(untouched_db)],
        ["workflows", "triage", "resolve", "   ", "--db-path", str(untouched_db)],
        ["workflows", "triage", "resolve", "BAD\r701", "--db-path", str(untouched_db)],
        ["workflows", "triage", "history", "   ", "--db-path", str(untouched_db)],
        ["workflows", "triage", "history", "BAD\x7f701", "--db-path", str(untouched_db)],
    ):
        code_bad, _, err_bad = _run_wf_cli(capsys, bad_args)
        assert code_bad == 1, f"Expected exit 1 for {bad_args}, got {code_bad}"
        assert "Error:" in err_bad
    assert not untouched_db.exists()


def test_workflows_cli_explicit_db_path_contextual_scalars_and_mixed_or_preflight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify explicit --db-path parity, delimited subject/site/item_id scalars, and mixed OR preflight."""
    from imednet.models.triage import TriageItem, TriageStatus
    from imednet_workflows.triage_store import TriageStore

    explicit_db = tmp_path / "custom_triage.sqlite3"

    # 1. workflows queries sync --db-path writes directly to explicit_db without origin nesting
    code_sync, _, err_sync = _run_wf_cli(
        capsys,
        [
            "workflows",
            "queries",
            "sync",
            "DEMO-STUDY",
            "--db-path",
            str(explicit_db),
            "--simulation",
            "--format",
            "json",
        ],
    )
    assert code_sync == 0, err_sync
    assert explicit_db.is_file()
    store = TriageStore(explicit_db)
    assert store.db_path == explicit_db.resolve()
    assert {it.item_id for it in store.get_queue("DEMO-STUDY")} == {
        "DEMO-STUDY:701",
        "DEMO-STUDY:702",
    }
    code_list, out_list, err_list = _run_wf_cli(
        capsys,
        [
            "workflows",
            "triage",
            "list",
            "DEMO-STUDY",
            "--db-path",
            str(explicit_db),
            "--format",
            "json",
        ],
    )
    assert code_list == 0, err_list
    assert {it["itemId"] for it in json.loads(out_list)["items"]} == {
        "DEMO-STUDY:701",
        "DEMO-STUDY:702",
    }

    # 2. Composite slash-delimited item_id works across triage assign / resolve / history
    composite_id = "DEMO-STUDY/SUB1/601/V_AGE"
    store.upsert_item(
        TriageItem(
            item_id=composite_id,
            study_key="DEMO-STUDY",
            status=TriageStatus.NEW,
            severity="medium",
        )
    )
    code_assign, out_assign, err_assign = _run_wf_cli(
        capsys,
        [
            "workflows",
            "triage",
            "assign",
            composite_id,
            "alice",
            "--db-path",
            str(explicit_db),
            "--format",
            "json",
        ],
    )
    assert code_assign == 0, err_assign
    assert json.loads(out_assign)["items"][0]["assignee"] == "alice"

    code_resolve, _, err_resolve = _run_wf_cli(
        capsys,
        [
            "workflows",
            "triage",
            "resolve",
            composite_id,
            "--db-path",
            str(explicit_db),
            "--format",
            "json",
        ],
    )
    assert code_resolve == 0, err_resolve

    code_hist, out_hist, err_hist = _run_wf_cli(
        capsys,
        [
            "workflows",
            "triage",
            "history",
            composite_id,
            "--db-path",
            str(explicit_db),
            "--format",
            "json",
        ],
    )
    assert code_hist == 0, err_hist
    assert json.loads(out_hist)["count"] >= 1

    # 3. Delimited --subject-key and --site-key succeed in workflows queries list
    code_delim, out_delim, err_delim = _run_wf_cli(
        capsys,
        [
            "workflows",
            "queries",
            "list",
            "DEMO-STUDY",
            "--subject-key",
            "01/001",
            "--site-key",
            "Site #1",
            "--simulation",
            "--format",
            "json",
        ],
    )
    assert code_delim == 0, err_delim
    assert json.loads(out_delim)["resource"] == "queries"

    # 4. Mixed OR status + upstream filter fails preflight with exit code 1 before SDK initialization
    sdk_called = False

    def _unexpected_sdk() -> object:
        nonlocal sdk_called
        sdk_called = True
        raise AssertionError(
            "SDK must not be initialized when mixed OR status filter fails preflight"
        )

    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", _unexpected_sdk)

    for mixed_cmd in (
        ["workflows", "queries", "list", "DEMO-STUDY", "-f", "status==OPEN,variable==V_AGE"],
        ["workflows", "queries", "counts", "DEMO-STUDY", "-f", "status==OPEN,variable==V_AGE"],
        ["workflows", "queries", "sync", "DEMO-STUDY", "-f", "status==OPEN,variable==V_AGE"],
        ["workflows", "triage", "sync", "DEMO-STUDY", "-f", "status==OPEN,variable==V_AGE"],
    ):
        code_or, out_or, err_or = _run_wf_cli(capsys, mixed_cmd)
        assert code_or == 1, f"Expected exit 1 for {mixed_cmd}, got {code_or}"
        assert out_or == ""
        assert "Cannot combine client-side 'status' filter" in err_or
        assert not sdk_called


def test_workflows_triage_simulation_parity_annotate_assign_status_and_grid_details(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify --simulation parity across all triage subcommands, triage annotate, assign --status, and grid details."""
    from imednet.cli.utils.grid import extract_item_details

    home_imednet = tmp_path / "home" / ".imednet"
    code_sync, _, err_sync = _run_wf_cli(
        capsys,
        [
            "workflows",
            "triage",
            "sync",
            "DEMO-STUDY",
            "--unresolved",
            "--simulation",
            "--format",
            "json",
        ],
    )
    assert code_sync == 0, err_sync
    assert (home_imednet / "simulation" / "triage.sqlite3").is_file()
    assert not (home_imednet / "edc.prod.imednetapi.com").exists()

    # assign --status UNDER_REVIEW logs transition history
    code_assign, out_assign, err_assign = _run_wf_cli(
        capsys,
        [
            "workflows",
            "triage",
            "assign",
            "DEMO-STUDY:701",
            "cdm_reviewer_1",
            "--status",
            "UNDER_REVIEW",
            "--comment",
            "Reviewing V_AGE demographic details",
            "--simulation",
            "--format",
            "json",
        ],
    )
    assert code_assign == 0, err_assign
    assigned = json.loads(out_assign)["items"][0]
    assert assigned["assignee"] == "cdm_reviewer_1"
    assert assigned["status"] == "UNDER_REVIEW"
    assert len(assigned["history"]) == 1
    assert assigned["history"][0]["fromStatus"] == "NEW"
    assert assigned["history"][0]["toStatus"] == "UNDER_REVIEW"
    assert assigned["history"][0]["userId"] == "cdm_reviewer_1"

    # triage annotate appends a PHI-scrubbed note without reassigning ownership
    code_ann, out_ann, err_ann = _run_wf_cli(
        capsys,
        [
            "workflows",
            "triage",
            "annotate",
            "DEMO-STUDY:701",
            "--comment",
            "Verified source for patient_name=Jane_Doe ssn=123-45-6789",
            "--simulation",
            "--format",
            "json",
        ],
    )
    assert code_ann == 0, err_ann
    annotated = json.loads(out_ann)["items"][0]
    assert annotated["assignee"] == "cdm_reviewer_1"
    assert annotated["status"] == "UNDER_REVIEW"
    assert "Jane_Doe" not in json.dumps(annotated)
    assert "123-45-6789" not in json.dumps(annotated)
    assert any("Verified source" in a["comment"] for a in annotated["annotations"])

    # counts, resolve, history all work with --simulation without creating live store
    code_counts, out_counts, err_counts = _run_wf_cli(
        capsys,
        ["workflows", "triage", "counts", "DEMO-STUDY", "--simulation", "--format", "json"],
    )
    assert code_counts == 0, err_counts
    counts_row = json.loads(out_counts)["items"][0]
    assert counts_row["studyKey"] == "DEMO-STUDY"
    assert counts_row["UNDER_REVIEW"] == 1
    assert counts_row["NEW"] == 1

    code_res, _, err_res = _run_wf_cli(
        capsys,
        [
            "workflows",
            "triage",
            "resolve",
            "DEMO-STUDY:701",
            "--user",
            "cdm_reviewer_1",
            "--comment",
            "Confirmed V_AGE",
            "--simulation",
            "--format",
            "json",
        ],
    )
    assert code_res == 0, err_res

    code_hist, out_hist, err_hist = _run_wf_cli(
        capsys,
        ["workflows", "triage", "history", "DEMO-STUDY:701", "--simulation", "--format", "json"],
    )
    assert code_hist == 0, err_hist
    assert len(json.loads(out_hist)["items"]) == 2
    assert not (home_imednet / "edc.prod.imednetapi.com").exists()

    # InteractiveDataGrid side panel detail extraction exposes all clinical Query context fields
    sim_store = TriageStore(home_imednet / "simulation" / "triage.sqlite3")
    item_701 = sim_store.get_triage_item("DEMO-STUDY:701")
    assert item_701 is not None
    meta, _ = extract_item_details(item_701)
    assert meta["subject_key"] == "SUBJ-001"
    assert meta["record_id"] == 601
    assert meta["variable"] == "V_AGE"
    assert meta["query_type"] == "record"
    assert meta["description"] == "Please verify demographic details."


def test_workflows_queries_list_pagination_sort_and_bare_groups_exit_zero(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify workflows queries list --limit/--all/--sort and exit code 0 on bare queries/triage/uat groups."""
    code_lim, out_lim, err_lim = _run_wf_cli(
        capsys,
        [
            "workflows",
            "queries",
            "list",
            "DEMO-STUDY",
            "--limit",
            "1",
            "--sort",
            "annotationId,asc",
            "--simulation",
            "--format",
            "json",
        ],
    )
    assert code_lim == 0, err_lim
    lim_payload = json.loads(out_lim)
    assert lim_payload["count"] == 1

    code_all, out_all, err_all = _run_wf_cli(
        capsys,
        [
            "workflows",
            "queries",
            "list",
            "DEMO-STUDY",
            "--all",
            "--sort",
            "annotationId,desc",
            "--simulation",
            "--format",
            "json",
        ],
    )
    assert code_all == 0, err_all
    assert json.loads(out_all)["count"] == 2

    code_conflict, _, err_conflict = _run_wf_cli(
        capsys,
        [
            "workflows",
            "queries",
            "list",
            "DEMO-STUDY",
            "--limit",
            "1",
            "--all",
            "--simulation",
        ],
    )
    assert code_conflict == 1
    assert "Cannot combine --limit and --all" in err_conflict

    for bare_group in (
        ["workflows", "queries"],
        ["workflows", "triage"],
        ["workflows", "uat"],
    ):
        code_bare, out_bare, err_bare = _run_wf_cli(capsys, bare_group)
        assert code_bare == 0, f"Expected exit 0 for {bare_group}, got {code_bare}: {err_bare}"
        assert "usage:" in out_bare.lower()
