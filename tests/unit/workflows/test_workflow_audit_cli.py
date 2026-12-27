"""Unit tests for `imednet workflows extract-audit-trail` and `ingest-revisions` CLI commands."""

from __future__ import annotations

import csv
import io
import json
import os
import stat
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from imednet import cli
from imednet.models.record_revisions import RecordRevision
from imednet.models.study_config import StudyConfiguration


class _Result:
    """CLI execution result."""

    def __init__(self, exit_code: int, stdout: str, stderr: str = "") -> None:
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


class _CliRunner:
    """Simple test runner for CLI invocations."""

    def invoke(self, app: Any, args: list[str]) -> _Result:
        out = io.StringIO()
        err = io.StringIO()
        exit_code = 0
        try:
            with redirect_stdout(out), redirect_stderr(err):
                app(args)
        except SystemExit as exc:
            exit_code = (
                int(exc.code) if isinstance(exc.code, int) else (0 if exc.code is None else 1)
            )
        return _Result(exit_code, out.getvalue(), err.getvalue())


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IMEDNET_API_KEY", "test-api-key")  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "test-security-key")  # pragma: allowlist secret


@pytest.fixture
def runner() -> _CliRunner:
    return _CliRunner()


@pytest.fixture
def sdk(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    mock_sdk = MagicMock()
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", MagicMock(return_value=mock_sdk))
    return mock_sdk


def test_workflows_extract_audit_trail_cli_bounds_chain_and_export(
    runner: _CliRunner,
    sdk: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify `imednet workflows extract-audit-trail` date bounds, chain validation, PHI masking, and export."""
    study_cfg = StudyConfiguration(studyKey="STUDY_WF", phiFields=["customIdentifier"])
    monkeypatch.setattr(
        "imednet_workflows.cli.resolve_study_configuration",
        lambda sk: study_cfg if sk == "STUDY_WF" else None,
    )

    rev2 = RecordRevision(
        studyKey="STUDY_WF",
        recordRevisionId=701,
        recordId=44,
        recordOid="REC-44",
        formKey="VS",
        subjectKey="SUBJ-44",
        recordRevision=2,
        dataRevision=1,
        recordStatus="Verified",
        user="pi_user",
        reasonForChange=(
            'Sign-off patientName="Hidden Person" '
            'payload={"variable": "customIdentifier", "value": "MRN-999"} '
            "https://edc.example.org/records?ssn=123-45-6789"
        ),
        deleted=False,
        dateCreated="2026-01-15T10:00:00Z",
    )
    rev3_deleted = RecordRevision(
        studyKey="STUDY_WF",
        recordRevisionId=702,
        recordId=44,
        recordOid="REC-44",
        formKey="VS",
        subjectKey="SUBJ-44",
        recordRevision=3,
        dataRevision=1,
        recordStatus="Verified",
        user="pi_user",
        reasonForChange="Voided duplicate entry",
        deleted=True,
        dateCreated="2026-01-16T10:00:00Z",
    )
    rev4_resurrected = RecordRevision(
        studyKey="STUDY_WF",
        recordRevisionId=703,
        recordId=44,
        recordOid="REC-44",
        formKey="VS",
        subjectKey="SUBJ-44",
        recordRevision=4,
        dataRevision=1,
        recordStatus="Verified",
        user="pi_user",
        reasonForChange="Invalid restore",
        deleted=False,
        dateCreated="2026-01-17T10:00:00Z",
    )

    extraction_wf = MagicMock()
    extraction_wf.extract_audit_trail.return_value = [rev2, rev3_deleted]
    monkeypatch.setattr(
        "imednet_workflows.cli.DataExtractionWorkflow",
        MagicMock(return_value=extraction_wf),
    )

    # 1. Valid date-bounded partial slice with --validate-chain and JSON envelope
    res_json = runner.invoke(
        cli.app,
        [
            "workflows",
            "extract-audit-trail",
            "STUDY_WF",
            "--start-date",
            "2026-01-10",
            "--end-date",
            "2026-01-20",
            "-f",
            "user==pi_user",
            "--validate-chain",
            "--format",
            "json",
        ],
    )
    assert res_json.exit_code == 0, res_json.stderr
    payload = json.loads(res_json.stdout)
    assert payload["resource"] == "record_revisions"
    assert payload["count"] == 2
    assert "Hidden Person" not in res_json.stdout
    assert "MRN-999" not in res_json.stdout
    assert "123-45-6789" not in res_json.stdout

    # 2. Export to JSON file with --no-mask-phi
    export_file = tmp_path / "audit_slice.json"
    res_export = runner.invoke(
        cli.app,
        [
            "workflows",
            "extract-audit-trail",
            "STUDY_WF",
            "--start-date",
            "2026-01-10",
            "--no-mask-phi",
            "-o",
            str(export_file),
        ],
    )
    assert res_export.exit_code == 0, res_export.stderr
    exported_items = json.loads(export_file.read_text(encoding="utf-8"))
    assert len(exported_items) == 2
    assert "Hidden Person" in exported_items[0]["reasonForChange"]
    assert "MRN-999" in exported_items[0]["reasonForChange"]

    # 3. Corrupted chain (deleted=True -> deleted=False) fails --validate-chain with exit code 1
    extraction_wf.extract_audit_trail.return_value = [rev2, rev3_deleted, rev4_resurrected]
    res_bad = runner.invoke(
        cli.app,
        [
            "workflows",
            "extract-audit-trail",
            "STUDY_WF",
            "--start-date",
            "2026-01-10",
            "--validate-chain",
        ],
    )
    assert res_bad.exit_code == 1
    assert "Chain validation failed" in res_bad.stderr

    # 4. Descending --sort queries pass --validate-chain while preserving descending caller output order
    rev1_full = RecordRevision(
        studyKey="STUDY_WF",
        recordRevisionId=700,
        recordId=44,
        recordOid=None,
        formKey="VS",
        subjectKey="SUBJ-44",
        recordRevision=1,
        dataRevision=1,
        recordStatus="Record Complete",
        user="crc_user",
        reasonForChange="Initial entry",
        deleted=False,
        dateCreated="01-14-2026 09:00:00",
    )
    descending_valid = [rev3_deleted, rev2, rev1_full]
    for sort_expr in ("recordRevision,desc", "dateCreated,desc"):
        extraction_wf.extract_audit_trail.return_value = list(descending_valid)
        res_desc = runner.invoke(
            cli.app,
            [
                "workflows",
                "extract-audit-trail",
                "STUDY_WF",
                "--sort",
                sort_expr,
                "--validate-chain",
                "--format",
                "json",
            ],
        )
        assert res_desc.exit_code == 0, res_desc.stderr
        desc_items = json.loads(res_desc.stdout)["items"]
        assert [item["recordRevision"] for item in desc_items] == [3, 2, 1]

    desc_export = tmp_path / "audit_desc.json"
    extraction_wf.extract_audit_trail.return_value = list(descending_valid)
    res_desc_file = runner.invoke(
        cli.app,
        [
            "workflows",
            "extract-audit-trail",
            "STUDY_WF",
            "--sort",
            "recordRevision,desc",
            "--validate-chain",
            "-o",
            str(desc_export),
        ],
    )
    assert res_desc_file.exit_code == 0, res_desc_file.stderr
    assert [
        item["recordRevision"] for item in json.loads(desc_export.read_text(encoding="utf-8"))
    ] == [3, 2, 1]

    # Tampered descending history still fails --validate-chain with exit code 1
    extraction_wf.extract_audit_trail.return_value = [
        rev4_resurrected,
        rev3_deleted,
        rev2,
        rev1_full,
    ]
    res_desc_tampered = runner.invoke(
        cli.app,
        [
            "workflows",
            "extract-audit-trail",
            "STUDY_WF",
            "--sort",
            "dateCreated,desc",
            "--validate-chain",
        ],
    )
    assert res_desc_tampered.exit_code == 1
    assert "Chain validation failed" in res_desc_tampered.stderr


def test_workflows_ingest_revisions_cli_duckdb_and_chain_guard(
    runner: _CliRunner,
    sdk: MagicMock,
    tmp_path: Path,
) -> None:
    """Verify `imednet workflows ingest-revisions` DuckDB persistence, replace isolation, chain guard, and --output."""
    duckdb = pytest.importorskip("duckdb")

    db_file = tmp_path / "cli_ingest.duckdb"
    study_a_revs = [
        RecordRevision(
            studyKey="STUDY_A",
            recordRevisionId=11,
            recordId=1,
            recordOid="REC-1",
            formKey="DM",
            subjectKey="S1",
            recordRevision=1,
            dataRevision=1,
            recordStatus="Record Incomplete",
            user="crc",
            reasonForChange='=CMD|Created {"patientName": "Secret Doe"}',
            deleted=False,
            dateCreated="2026-01-01T10:00:00Z",
        ),
        RecordRevision(
            studyKey="STUDY_A",
            recordRevisionId=12,
            recordId=1,
            recordOid="REC-1",
            formKey="DM",
            subjectKey="S1",
            recordRevision=2,
            dataRevision=1,
            recordStatus="Verified",
            user="pi",
            reasonForChange="PI sign-off",
            deleted=False,
            dateCreated="2026-01-02T10:00:00Z",
        ),
    ]
    study_b_revs = [
        RecordRevision(
            studyKey="STUDY_B",
            recordRevisionId=21,
            recordId=9,
            recordOid="REC-9",
            formKey="VS",
            subjectKey="S9",
            recordRevision=1,
            dataRevision=1,
            recordStatus="Record Complete",
            user="crc_b",
            reasonForChange="Initial",
            deleted=False,
            dateCreated="2026-01-03T10:00:00Z",
        )
    ]

    sdk.get_record_revisions.side_effect = [
        study_b_revs,
        study_a_revs,
        study_a_revs,
        study_a_revs,
    ]

    # Seed STUDY_B first
    res_b = runner.invoke(
        cli.app,
        [
            "workflows",
            "ingest-revisions",
            "STUDY_B",
            "--db-path",
            str(db_file),
            "--mode",
            "append",
            "--format",
            "json",
        ],
    )
    assert res_b.exit_code == 0, res_b.stderr

    # Ingest STUDY_A with --mode replace, --validate-chain, and --output JSON
    out_history = tmp_path / "study_a_history.json"
    res_a = runner.invoke(
        cli.app,
        [
            "workflows",
            "ingest-revisions",
            "STUDY_A",
            "--db-path",
            str(db_file),
            "--mode",
            "replace",
            "--validate-chain",
            "-o",
            str(out_history),
        ],
    )
    assert res_a.exit_code == 0, res_a.stderr
    exported = json.loads(out_history.read_text(encoding="utf-8"))
    assert len(exported) == 2
    assert exported[0]["change_type"] == "created"
    assert exported[1]["change_type"] == "status_changed"
    assert exported[1]["data_changed"] is False
    assert "Secret Doe" not in json.dumps(exported)

    # Also verify CSV export sanitizes spreadsheet formula prefixes
    out_csv = tmp_path / "study_a_history.csv"
    res_csv = runner.invoke(
        cli.app,
        [
            "workflows",
            "ingest-revisions",
            "STUDY_A",
            "--db-path",
            str(db_file),
            "-o",
            str(out_csv),
        ],
    )
    assert res_csv.exit_code == 0, res_csv.stderr
    with out_csv.open("r", encoding="utf-8") as fh:
        csv_rows = list(csv.DictReader(fh))
    assert len(csv_rows) == 2
    assert csv_rows[0]["reason_for_change"].startswith("'=CMD")

    # Confirm STUDY_B remained untouched by STUDY_A's --mode replace
    conn = duckdb.connect(str(db_file), read_only=True)
    try:
        studies = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT study_key FROM bronze_revisions ORDER BY study_key"
            ).fetchall()
        ]
        assert studies == ["STUDY_A", "STUDY_B"]
    finally:
        conn.close()

    # Invalid strict chain (starts at revision 2 without date bounds) aborts before mutating DuckDB
    sdk.get_record_revisions.side_effect = [[study_a_revs[1]]]
    res_invalid = runner.invoke(
        cli.app,
        [
            "workflows",
            "ingest-revisions",
            "STUDY_A",
            "--db-path",
            str(db_file),
            "--mode",
            "replace",
            "--validate-chain",
        ],
    )
    assert res_invalid.exit_code == 1
    assert "Chain validation failed" in res_invalid.stderr


def _make_rev(
    *,
    revision_id: int,
    record_id: int,
    record_revision: int,
    data_revision: int,
    record_status: str = "Complete",
    deleted: bool = False,
    date_created: str = "2026-01-10T10:00:00Z",
) -> RecordRevision:
    return RecordRevision(
        studyKey="STUDY",
        recordRevisionId=revision_id,
        recordId=record_id,
        recordOid=f"REC-{record_id}",
        formKey="F_VS",
        subjectKey=f"SUBJ-{record_id}",
        siteId=201,
        intervalId=401,
        recordRevision=record_revision,
        dataRevision=data_revision,
        recordStatus=record_status,
        user="crc_user",
        role="CRC",
        reasonForChange="Routine update",
        deleted=deleted,
        dateCreated=date_created,
        lastUpdated=date_created,
    )


def test_ingest_revisions_simulation_persists_default_lakehouse_and_skips_curses(
    runner: _CliRunner,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """`ingest-revisions STUDY --simulation` writes ~/.imednet/simulation/audit_lakehouse.duckdb and keeps CWD clean."""
    duckdb = pytest.importorskip("duckdb")
    cwd_dir = tmp_path / "cwd"
    home_dir = tmp_path / "home"
    cwd_dir.mkdir()
    home_dir.mkdir()
    monkeypatch.chdir(cwd_dir)
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.delenv("IMEDNET_AUDIT_LAKEHOUSE_DB_PATH", raising=False)
    monkeypatch.setattr("imednet.cli.utils.grid.is_interactive_terminal", lambda: True)

    def _forbid_curses(**_kwargs: object) -> bool:
        raise AssertionError("ingest-revisions summary must not open interactive curses grid")

    monkeypatch.setattr("imednet.cli.utils.grid.run_interactive_grid", _forbid_curses)

    res = runner.invoke(cli.app, ["workflows", "ingest-revisions", "STUDY", "--simulation"])
    captured = capsys.readouterr()
    combined_out = res.stdout + captured.out
    assert res.exit_code == 0, res.stderr + captured.err
    assert "Found 1 ingested revisions:" in combined_out

    default_db = home_dir / ".imednet" / "simulation" / "audit_lakehouse.duckdb"
    assert default_db.is_file()
    assert list(cwd_dir.iterdir()) == []
    # Rich table output may wrap long paths across lines; normalize whitespace when checking display
    assert str(default_db) in "".join(combined_out.split())

    if os.name == "posix":
        assert stat.S_IMODE((home_dir / ".imednet").stat().st_mode) == 0o700
        assert stat.S_IMODE(default_db.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(default_db.stat().st_mode) == 0o600

    conn = duckdb.connect(str(default_db), read_only=True)
    try:
        for obj_name in (
            "bronze_revisions",
            "record_revisions",
            "silver_current_state",
            "silver_current_state_STUDY",
            "silver_records_history",
            "silver_records_history_STUDY",
        ):
            count_row = conn.execute(f'SELECT COUNT(*) FROM "{obj_name}"').fetchone()
            assert count_row is not None and count_row[0] > 0
    finally:
        conn.close()


def test_ingest_revisions_memory_db_succeeds_without_and_with_output_file(
    runner: _CliRunner,
    sdk: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """`ingest-revisions --db-path :memory:` succeeds without -o (including --validate-chain) and with -o."""
    pytest.importorskip("duckdb")
    cwd_dir = tmp_path / "cwd"
    home_dir = tmp_path / "home"
    cwd_dir.mkdir()
    home_dir.mkdir()
    monkeypatch.chdir(cwd_dir)
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.delenv("IMEDNET_AUDIT_LAKEHOUSE_DB_PATH", raising=False)

    sdk.get_record_revisions.return_value = [
        _make_rev(
            revision_id=101,
            record_id=1,
            record_revision=1,
            data_revision=1,
            date_created="2026-01-10T10:00:00Z",
        )
    ]

    res_ephemeral = runner.invoke(
        cli.app,
        [
            "workflows",
            "ingest-revisions",
            "STUDY",
            "--db-path",
            ":memory:",
            "--validate-chain",
            "--format",
            "json",
        ],
    )
    assert res_ephemeral.exit_code == 0, res_ephemeral.stderr
    payload = json.loads(res_ephemeral.stdout)
    assert payload["resource"] == "revisions_ingestion"
    assert payload["items"][0]["db_path"] == ":memory:"
    assert payload["items"][0]["validated_chain"] is True
    assert payload["items"][0]["inserted"] == 1
    assert list(cwd_dir.iterdir()) == []
    assert list(home_dir.iterdir()) == []

    out_json = tmp_path / "ephemeral_history.json"
    res_with_out = runner.invoke(
        cli.app,
        [
            "workflows",
            "ingest-revisions",
            "STUDY",
            "--db-path",
            ":memory:",
            "-o",
            str(out_json),
        ],
    )
    assert res_with_out.exit_code == 0, res_with_out.stderr
    exported = json.loads(out_json.read_text(encoding="utf-8"))
    assert len(exported) == 1
    assert exported[0]["change_type"] == "created"


def test_ingest_revisions_isolates_distinct_live_origins_and_honors_env_override(
    runner: _CliRunner,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Distinct live origins write separate ~/.imednet/<origin>/audit_lakehouse.duckdb files; env override is unscoped."""
    duckdb = pytest.importorskip("duckdb")
    cwd_dir = tmp_path / "cwd"
    home_dir = tmp_path / "home"
    cwd_dir.mkdir()
    home_dir.mkdir()
    monkeypatch.chdir(cwd_dir)
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.delenv("IMEDNET_AUDIT_LAKEHOUSE_DB_PATH", raising=False)
    monkeypatch.delenv("IMEDNET_SIMULATION_MODE", raising=False)

    sdk_alpha = MagicMock()
    sdk_alpha.base_url = "https://alpha.edc.example.test/api/v1/edc"
    sdk_alpha.get_record_revisions.return_value = [
        _make_rev(revision_id=1001, record_id=1, record_revision=1, data_revision=1)
    ]

    sdk_beta = MagicMock()
    sdk_beta.base_url = "https://beta.edc.example.test:8443/api/v1/edc"
    sdk_beta.get_record_revisions.return_value = [
        _make_rev(revision_id=2001, record_id=2, record_revision=1, data_revision=1)
    ]

    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda **_kw: sdk_alpha)
    res_alpha = runner.invoke(
        cli.app,
        ["workflows", "ingest-revisions", "STUDY", "--format", "json"],
    )
    assert res_alpha.exit_code == 0, res_alpha.stderr
    alpha_db = home_dir / ".imednet" / "alpha.edc.example.test" / "audit_lakehouse.duckdb"
    assert json.loads(res_alpha.stdout)["items"][0]["db_path"] == str(alpha_db)
    assert alpha_db.is_file()

    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda **_kw: sdk_beta)
    res_beta = runner.invoke(
        cli.app,
        ["workflows", "ingest-revisions", "STUDY", "--format", "json"],
    )
    assert res_beta.exit_code == 0, res_beta.stderr
    beta_db = home_dir / ".imednet" / "beta.edc.example.test_8443" / "audit_lakehouse.duckdb"
    assert json.loads(res_beta.stdout)["items"][0]["db_path"] == str(beta_db)
    assert beta_db.is_file()
    assert list(cwd_dir.iterdir()) == []

    for db_file, expected_rev_id in ((alpha_db, 1001), (beta_db, 2001)):
        if os.name == "posix":
            assert stat.S_IMODE(db_file.parent.stat().st_mode) == 0o700
            assert stat.S_IMODE(db_file.stat().st_mode) == 0o600
        conn = duckdb.connect(str(db_file), read_only=True)
        try:
            rev_ids = [
                r[0]
                for r in conn.execute("SELECT record_revision_id FROM bronze_revisions").fetchall()
            ]
            assert rev_ids == [expected_rev_id]
        finally:
            conn.close()

    # IMEDNET_AUDIT_LAKEHOUSE_DB_PATH overrides default without origin rewriting
    env_db = tmp_path / "env_dir" / "pipeline.duckdb"
    monkeypatch.setenv("IMEDNET_AUDIT_LAKEHOUSE_DB_PATH", str(env_db))
    res_env = runner.invoke(
        cli.app,
        ["workflows", "ingest-revisions", "STUDY", "--format", "json"],
    )
    assert res_env.exit_code == 0, res_env.stderr
    assert json.loads(res_env.stdout)["items"][0]["db_path"] == str(env_db)
    assert env_db.is_file()
    assert not (tmp_path / "env_dir" / "beta.edc.example.test_8443").exists()
    if os.name == "posix":
        assert stat.S_IMODE(env_db.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(env_db.stat().st_mode) == 0o600

    # IMEDNET_AUDIT_LAKEHOUSE_DB_PATH=:memory: runs ephemerally
    monkeypatch.setenv("IMEDNET_AUDIT_LAKEHOUSE_DB_PATH", ":memory:")
    res_env_mem = runner.invoke(
        cli.app,
        ["workflows", "ingest-revisions", "STUDY", "--format", "json"],
    )
    assert res_env_mem.exit_code == 0, res_env_mem.stderr
    assert json.loads(res_env_mem.stdout)["items"][0]["db_path"] == ":memory:"


def test_duckdb_centralizer_posix_hardening_wal_and_traversal_rejection(
    runner: _CliRunner,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify explicit --db-path 0700/0600 hardening (including .wal), OSError suppression, and traversal rejection."""
    pytest.importorskip("duckdb")
    from imednet_workflows.duckdb_centralizer import DuckDBIngestionWorkflow

    custom_db = tmp_path / "custom" / "nested" / "custom.duckdb"
    sdk = MagicMock()
    sdk.get_record_revisions.return_value = [
        _make_rev(revision_id=3001, record_id=3, record_revision=1, data_revision=1)
    ]

    with DuckDBIngestionWorkflow(sdk, db_path=str(custom_db)) as wf:
        wf.ingest_revisions("STUDY")
        if os.name == "posix":
            assert stat.S_IMODE((tmp_path / "custom").stat().st_mode) == 0o700
            assert stat.S_IMODE(custom_db.parent.stat().st_mode) == 0o700
            assert stat.S_IMODE(custom_db.stat().st_mode) == 0o600
            wal_file = Path(f"{custom_db}.wal")
            if wal_file.exists():
                assert stat.S_IMODE(wal_file.stat().st_mode) == 0o600

    if os.name == "posix":
        assert stat.S_IMODE(custom_db.stat().st_mode) == 0o600

    # Gracefully ignore OSError from os.chmod on unsupported filesystems
    chmod_err_db = tmp_path / "chmod_err" / "db.duckdb"
    monkeypatch.setattr(
        "imednet_workflows._store_paths.os.chmod",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("unsupported fs")),
    )
    with DuckDBIngestionWorkflow(sdk, db_path=str(chmod_err_db)) as wf_err:
        assert wf_err.ingest_revisions("STUDY") == 1
    assert chmod_err_db.is_file()

    # Unsafe origin URLs are rejected before creating directories
    bad_home = tmp_path / "bad_home"
    bad_home.mkdir()
    monkeypatch.setenv("HOME", str(bad_home))
    monkeypatch.delenv("IMEDNET_AUDIT_LAKEHOUSE_DB_PATH", raising=False)
    monkeypatch.delenv("IMEDNET_SIMULATION_MODE", raising=False)
    bad_sdk = MagicMock()
    bad_sdk.base_url = "https://edc.example.test/../../escaped"
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda **_kw: bad_sdk)

    res_bad_origin = runner.invoke(
        cli.app,
        ["workflows", "ingest-revisions", "STUDY"],
    )
    assert res_bad_origin.exit_code == 1
    assert "Error:" in res_bad_origin.stderr
    assert not (bad_home / ".imednet").exists()


def test_ingest_revisions_export_orders_null_revisions_and_ties_first(
    runner: _CliRunner,
    sdk: MagicMock,
    tmp_path: Path,
) -> None:
    """`-o` JSON and CSV exports place null revisions and null data_revision ties first."""
    pytest.importorskip("duckdb")
    revs = [
        _make_rev(
            revision_id=603,
            record_id=15,
            record_revision=1,
            data_revision=1,
            record_status="Complete",
            date_created="2026-01-12T08:00:00Z",
        ),
        RecordRevision.model_construct(
            study_key="STUDY",
            record_revision_id=601,
            record_id=15,
            record_oid="REC-15",
            form_key="F_VS",
            subject_key="SUBJ-15",
            site_id=201,
            interval_id=401,
            record_revision=None,
            data_revision=0,
            record_status="Incomplete",
            user="crc_user",
            role="CRC",
            reason_for_change="Initial draft",
            deleted=False,
            date_created="2026-01-10T08:00:00Z",
            last_updated="2026-01-10T08:00:00Z",
        ),
        RecordRevision.model_construct(
            study_key="STUDY",
            record_revision_id=602,
            record_id=15,
            record_oid="REC-15",
            form_key="F_VS",
            subject_key="SUBJ-15",
            site_id=201,
            interval_id=401,
            record_revision=1,
            data_revision=None,
            record_status="Incomplete",
            user="crc_user",
            role="CRC",
            reason_for_change="Numbered without data_revision",
            deleted=False,
            date_created="2026-01-11T08:00:00Z",
            last_updated="2026-01-11T08:00:00Z",
        ),
    ]
    sdk.get_record_revisions.side_effect = [revs, revs]

    out_json = tmp_path / "mixed_chain.json"
    res_json = runner.invoke(
        cli.app,
        [
            "workflows",
            "ingest-revisions",
            "STUDY",
            "--db-path",
            ":memory:",
            "-o",
            str(out_json),
        ],
    )
    assert res_json.exit_code == 0, res_json.stderr
    json_rows = json.loads(out_json.read_text(encoding="utf-8"))
    assert [r["record_revision_id"] for r in json_rows] == [601, 602, 603]
    assert [r["record_revision"] for r in json_rows] == [None, 1, 1]
    assert [r["data_revision"] for r in json_rows] == [0, None, 1]
    assert [r["change_type"] for r in json_rows] == [
        "created",
        "metadata_updated",
        "data_updated",
    ]
    assert [r["is_current"] for r in json_rows] == [False, False, True]
    assert json_rows[0]["valid_to"] == json_rows[1]["valid_from"]
    assert json_rows[1]["valid_to"] == json_rows[2]["valid_from"]
    assert json_rows[2]["valid_to"] is None

    out_csv = tmp_path / "mixed_chain.csv"
    res_csv = runner.invoke(
        cli.app,
        [
            "workflows",
            "ingest-revisions",
            "STUDY",
            "--db-path",
            ":memory:",
            "-o",
            str(out_csv),
        ],
    )
    assert res_csv.exit_code == 0, res_csv.stderr
    with out_csv.open(encoding="utf-8", newline="") as fh:
        csv_rows = list(csv.DictReader(fh))
    assert [r["record_revision_id"] for r in csv_rows] == ["601", "602", "603"]
    assert [r["record_revision"] for r in csv_rows] == ["", "1", "1"]
    assert [r["is_current"] for r in csv_rows] == ["False", "False", "True"]


def test_ingest_revisions_output_omits_deleted_by_default_and_keeps_with_flag(
    runner: _CliRunner,
    sdk: MagicMock,
    tmp_path: Path,
) -> None:
    """`-o` exports omit `deleted = True` rows by default and keep them with `--include-deleted`."""
    pytest.importorskip("duckdb")
    db_file = tmp_path / "deleted_filter.duckdb"
    revs = [
        _make_rev(
            revision_id=501,
            record_id=10,
            record_revision=1,
            data_revision=1,
            deleted=False,
            date_created="2026-01-10T08:00:00Z",
        ),
        _make_rev(
            revision_id=502,
            record_id=10,
            record_revision=2,
            data_revision=1,
            deleted=True,
            date_created="2026-01-11T08:00:00Z",
        ),
    ]
    sdk.get_record_revisions.side_effect = [revs, revs]

    out_default = tmp_path / "history_default.json"
    res_default = runner.invoke(
        cli.app,
        [
            "workflows",
            "ingest-revisions",
            "STUDY",
            "--db-path",
            str(db_file),
            "-o",
            str(out_default),
        ],
    )
    assert res_default.exit_code == 0, res_default.stderr
    rows_default = json.loads(out_default.read_text(encoding="utf-8"))
    assert [r["record_revision"] for r in rows_default] == [1]
    assert all(not r["deleted"] for r in rows_default)

    out_incl = tmp_path / "history_include_deleted.json"
    res_incl = runner.invoke(
        cli.app,
        [
            "workflows",
            "ingest-revisions",
            "STUDY",
            "--db-path",
            str(db_file),
            "--include-deleted",
            "-o",
            str(out_incl),
        ],
    )
    assert res_incl.exit_code == 0, res_incl.stderr
    rows_incl = json.loads(out_incl.read_text(encoding="utf-8"))
    assert [r["record_revision"] for r in rows_incl] == [1, 2]
    assert [r["deleted"] for r in rows_incl] == [False, True]


def test_ingest_revisions_validate_chain_fetches_once_and_rolls_back_tombstone_violation(
    runner: _CliRunner,
    sdk: MagicMock,
    tmp_path: Path,
) -> None:
    """Appending rev 5 deleted=False onto rev 2 deleted=True with --validate-chain fetches once and rolls back."""
    duckdb = pytest.importorskip("duckdb")
    db_file = tmp_path / "rollback_tombstone.duckdb"

    sdk.get_record_revisions.return_value = [
        _make_rev(
            revision_id=701,
            record_id=20,
            record_revision=2,
            data_revision=1,
            record_status="Verified",
            deleted=True,
            date_created="2026-01-10T12:00:00Z",
        )
    ]
    res_seed = runner.invoke(
        cli.app,
        [
            "workflows",
            "ingest-revisions",
            "STUDY",
            "--db-path",
            str(db_file),
            "--start-date",
            "2026-01-10",
            "--format",
            "json",
        ],
    )
    assert res_seed.exit_code == 0, res_seed.stderr

    sdk.get_record_revisions.reset_mock()
    sdk.get_record_revisions.return_value = [
        _make_rev(
            revision_id=705,
            record_id=20,
            record_revision=5,
            data_revision=1,
            record_status="Verified",
            deleted=False,
            date_created="2026-01-15T12:00:00Z",
        )
    ]
    res_append = runner.invoke(
        cli.app,
        [
            "workflows",
            "ingest-revisions",
            "STUDY",
            "--db-path",
            str(db_file),
            "--start-date",
            "2026-01-15",
            "--validate-chain",
        ],
    )
    assert res_append.exit_code == 1
    assert "Chain validation failed" in res_append.stderr
    assert sdk.get_record_revisions.call_count == 1

    conn = duckdb.connect(str(db_file), read_only=True)
    try:
        rows = conn.execute(
            "SELECT record_revision, deleted FROM bronze_revisions WHERE study_key = 'STUDY'"
        ).fetchall()
        assert rows == [(2, True)]
    finally:
        conn.close()


def test_workflow_cli_training_base_url_redacts_mixed_case_and_non_string_phi(
    runner: _CliRunner,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Training base_url PHI config redacts V_AGE, aeTerm, recordOid, and siteId without warnings."""
    import warnings

    duckdb = pytest.importorskip("duckdb")
    from imednet import ImednetSDK
    from imednet.models.records import Record
    from imednet.models.study_config import StudyConfiguration
    from imednet.simulation import SimulationState, create_simulation_transport
    from imednet_workflows.config_version_control import ConfigVersionStore

    monkeypatch.delenv("IMEDNET_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_BASE_URL", raising=False)
    monkeypatch.setenv("IMEDNET_CONFIG_DB_PATH", str(tmp_path / "cfg" / "versions.sqlite3"))

    state = SimulationState()
    transport = create_simulation_transport(state)
    trn_sdk = ImednetSDK(
        api_key="trn-api-key",  # pragma: allowlist secret
        security_key="trn-sec-key",  # pragma: allowlist secret
        base_url="https://edc.trn.imednetapi.com",
        transport=transport,
        simulation_mode=True,
    )
    trn_store = ConfigVersionStore(sdk=trn_sdk)
    trn_store.commit_config(
        "STUDY",
        StudyConfiguration(
            study_key="STUDY",
            phi_fields=["V_AGE", "aeTerm", "recordOid", "siteId", "subjectKey"],
        ),
        desc="Training PHI policy",
        sdk=trn_sdk,
    )

    sample_rec = Record.model_validate(
        {
            "studyKey": "STUDY",
            "recordId": 601,
            "recordOid": "OID-TRN-601",
            "subjectKey": "SUBJ-TRN-1",
            "siteId": 201,
            "formKey": "F_AE",
            "recordStatus": "Verified",
            "recordData": {"V_AGE": 52, "aeTerm": "Severe Vertigo", "SAFE_VAR": "ok"},
        }
    )
    sample_rev = RecordRevision.model_validate(
        {
            "recordRevisionId": 8801,
            "studyKey": "STUDY",
            "recordId": 601,
            "recordOid": "OID-TRN-601",
            "recordRevision": 2,
            "dataRevision": 1,
            "recordStatus": "Verified",
            "subjectKey": "SUBJ-TRN-1",
            "siteId": 201,
            "formKey": "F_AE",
            "intervalId": 401,
            "role": "CRC",
            "user": "crc_trn",
            "reasonForChange": "Updated V_AGE=52 aeTerm='Severe Vertigo' recordOid=OID-TRN-601 siteId=201",
            "deleted": False,
            "dateCreated": "2026-02-01T10:00:00Z",
            "lastUpdated": "2026-02-01T10:00:00Z",
        }
    )

    monkeypatch.setattr(trn_sdk, "get_records", lambda *a, **kw: [sample_rec])
    monkeypatch.setattr(
        trn_sdk,
        "get_subjects",
        lambda *a, **kw: (
            [{"studyKey": "STUDY", "subjectKey": "SUBJ-TRN-1", "siteId": 201}]
            if kw.get("subject_key") == "SUBJ-TRN-1"
            else []
        ),
    )
    monkeypatch.setattr(trn_sdk, "get_visits", lambda *a, **kw: [])
    monkeypatch.setattr(trn_sdk, "get_queries", lambda *a, **kw: [])
    monkeypatch.setattr(trn_sdk, "get_record_revisions", lambda *a, **kw: [sample_rev])
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda **_kw: trn_sdk)
    monkeypatch.setattr(trn_sdk, "close", lambda: None)

    with warnings.catch_warnings(record=True) as caught_warnings:
        warnings.simplefilter("always")

        res_rec = runner.invoke(
            cli.app,
            ["workflows", "extract-records", "STUDY", "--format", "json"],
        )
        assert res_rec.exit_code == 0, res_rec.stderr
        rec_item = json.loads(res_rec.stdout)["items"][0]
        assert rec_item["recordOid"] == "***MASKED***"
        assert rec_item["siteId"] == "***MASKED***"
        assert rec_item["recordData"]["V_AGE"] == "***MASKED***"
        assert rec_item["recordData"]["aeTerm"] == "***MASKED***"
        assert rec_item["recordData"]["SAFE_VAR"] == "ok"
        assert rec_item["subjectKey"] == "SUBJ-TRN-1"
        assert rec_item["recordId"] == 601

        res_subj = runner.invoke(
            cli.app,
            ["subject-data", "STUDY", "SUBJ-TRN-1", "--format", "json"],
        )
        assert res_subj.exit_code == 0, res_subj.stderr
        subj_item = json.loads(res_subj.stdout)["items"][0]
        subj_rec = subj_item["records"][0]
        assert subj_rec["recordOid"] == "***MASKED***"
        assert subj_rec["siteId"] == "***MASKED***"
        assert subj_rec["recordData"]["V_AGE"] == "***MASKED***"
        assert subj_rec["recordData"]["aeTerm"] == "***MASKED***"
        assert subj_rec["subjectKey"] == "SUBJ-TRN-1"

        res_audit_json = runner.invoke(
            cli.app,
            ["workflows", "extract-audit-trail", "STUDY", "--format", "json"],
        )
        assert res_audit_json.exit_code == 0, res_audit_json.stderr
        audit_json_item = json.loads(res_audit_json.stdout)["items"][0]
        assert audit_json_item["recordOid"] == "***MASKED***"
        assert audit_json_item["siteId"] == "***MASKED***"
        assert audit_json_item["subjectKey"] == "SUBJ-TRN-1"
        for secret in ("52", "Severe Vertigo", "OID-TRN-601", "201"):
            assert secret not in audit_json_item["reasonForChange"]

        out_audit = tmp_path / "trn_audit.json"
        res_audit = runner.invoke(
            cli.app,
            ["workflows", "extract-audit-trail", "STUDY", "-o", str(out_audit)],
        )
        assert res_audit.exit_code == 0, res_audit.stderr
        audit_item = json.loads(out_audit.read_text(encoding="utf-8"))[0]
        assert audit_item["recordOid"] == "***MASKED***"
        assert audit_item["siteId"] == "***MASKED***"
        assert audit_item["subjectKey"] == "SUBJ-TRN-1"
        for secret in ("52", "Severe Vertigo", "OID-TRN-601", "201"):
            assert secret not in audit_item["reasonForChange"]

        db_file = tmp_path / "trn_lakehouse.duckdb"
        out_hist = tmp_path / "trn_history.json"
        res_ing = runner.invoke(
            cli.app,
            [
                "workflows",
                "ingest-revisions",
                "STUDY",
                "--db-path",
                str(db_file),
                "--start-date",
                "2026-02-01",
                "-o",
                str(out_hist),
            ],
        )
        assert res_ing.exit_code == 0, res_ing.stderr
        hist_item = json.loads(out_hist.read_text(encoding="utf-8"))[0]
        assert hist_item["change_type"] == "window_baseline"
        assert hist_item["data_changed"] is None
        assert hist_item["record_oid"] == "***MASKED***"
        assert hist_item["site_id"] == "***MASKED***"
        assert hist_item["subject_key"] == "SUBJ-TRN-1"
        for secret in ("52", "Severe Vertigo", "OID-TRN-601", "201"):
            assert secret not in hist_item["reason_for_change"]

    pydantic_warnings = [
        w
        for w in caught_warnings
        if "PydanticSerialization" in type(w.message).__name__ or "Pydantic" in str(w.message)
    ]
    assert pydantic_warnings == []

    conn = duckdb.connect(str(db_file), read_only=True)
    try:
        bronze_row = conn.execute(
            "SELECT record_oid, site_id, subject_key, reason_for_change FROM bronze_revisions"
        ).fetchone()
        assert bronze_row is not None
        assert bronze_row[0] == "***MASKED***"
        assert bronze_row[1] is None
        assert bronze_row[2] == "SUBJ-TRN-1"
        for secret in ("52", "Severe Vertigo", "OID-TRN-601", "201"):
            assert secret not in bronze_row[3]
    finally:
        conn.close()


def test_ingest_revisions_profile_scoping_and_preexisting_profile_dir_hardening(
    runner: _CliRunner,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """CLI ingest-revisions isolates profiled lakehouses and hardens pre-existing profile dirs to 0700."""
    duckdb = pytest.importorskip("duckdb")
    from imednet_workflows.duckdb_centralizer import DuckDBIngestionWorkflow

    home_dir = tmp_path / "home"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.delenv("IMEDNET_AUDIT_LAKEHOUSE_DB_PATH", raising=False)
    monkeypatch.delenv("IMEDNET_SIMULATION_MODE", raising=False)

    from imednet.profiles import ProfileConfig, upsert_profile

    for prof_name in ("sponsor_a", "sponsor_b"):
        upsert_profile(
            ProfileConfig(
                name=prof_name,
                base_url="https://shared.edc.example.test/api/v1/edc",
            )
        )

    # Pre-create profile-nested leaf directory with loose 0755 permissions to verify hardening
    preexisting_dir = home_dir / ".imednet" / "profiles" / "sponsor_a" / "shared.edc.example.test"
    preexisting_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(preexisting_dir, 0o755)
        assert stat.S_IMODE(preexisting_dir.stat().st_mode) == 0o755

    sdk_a = MagicMock()
    sdk_a.profile = "sponsor_a"
    sdk_a.base_url = "https://shared.edc.example.test/api/v1/edc"
    sdk_a.get_record_revisions.return_value = [
        _make_rev(revision_id=4001, record_id=4, record_revision=1, data_revision=1)
    ]

    sdk_b = MagicMock()
    sdk_b.profile = "sponsor_b"
    sdk_b.base_url = "https://shared.edc.example.test/api/v1/edc"
    sdk_b.get_record_revisions.return_value = [
        _make_rev(revision_id=5001, record_id=5, record_revision=1, data_revision=1)
    ]

    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda **_kw: sdk_a)
    res_a = runner.invoke(
        cli.app,
        ["--profile", "sponsor_a", "workflows", "ingest-revisions", "STUDY", "--format", "json"],
    )
    assert res_a.exit_code == 0, res_a.stderr
    db_a = preexisting_dir / "audit_lakehouse.duckdb"
    assert json.loads(res_a.stdout)["items"][0]["db_path"] == str(db_a)
    assert db_a.is_file()

    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda **_kw: sdk_b)
    res_b = runner.invoke(
        cli.app,
        ["--profile", "sponsor_b", "workflows", "ingest-revisions", "STUDY", "--format", "json"],
    )
    assert res_b.exit_code == 0, res_b.stderr
    db_b = (
        home_dir
        / ".imednet"
        / "profiles"
        / "sponsor_b"
        / "shared.edc.example.test"
        / "audit_lakehouse.duckdb"
    )
    assert json.loads(res_b.stdout)["items"][0]["db_path"] == str(db_b)
    assert db_b.is_file()

    for db_file, expected_rev_id in ((db_a, 4001), (db_b, 5001)):
        if os.name == "posix":
            assert stat.S_IMODE(db_file.parent.stat().st_mode) == 0o700
            assert stat.S_IMODE(db_file.stat().st_mode) == 0o600
        conn = duckdb.connect(str(db_file), read_only=True)
        try:
            rev_ids = [
                r[0]
                for r in conn.execute("SELECT record_revision_id FROM bronze_revisions").fetchall()
            ]
            assert rev_ids == [expected_rev_id]
        finally:
            conn.close()

    # Pre-existing directory outside .imednet is NOT forcibly chmod'd to 0700
    external_dir = tmp_path / "external_dir"
    external_dir.mkdir(mode=0o755)
    if os.name == "posix":
        os.chmod(external_dir, 0o755)
    external_db = external_dir / "custom.duckdb"
    with DuckDBIngestionWorkflow(sdk_a, db_path=str(external_db)):
        pass
    if os.name == "posix":
        assert stat.S_IMODE(external_dir.stat().st_mode) == 0o755
