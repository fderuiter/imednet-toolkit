"""Unit tests for cli."""

import importlib
import importlib.util
import io
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import ANY, MagicMock

import pytest


class Result:
    def __init__(self, exit_code, stdout, stderr=""):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr
        self.output = stdout + stderr


class _TTYStringIO(io.StringIO):
    def isatty(self) -> bool:
        return True


class CliRunner:
    def invoke(self, app, args, tty: bool = False):
        from contextlib import redirect_stderr, redirect_stdout

        out = _TTYStringIO() if tty else io.StringIO()
        err = io.StringIO()
        exit_code = 0
        try:
            with redirect_stdout(out), redirect_stderr(err):
                if hasattr(app, "parse_args"):
                    pass
                app(args)
        except SystemExit as e:
            exit_code = e.code or 0
        except Exception:
            import traceback

            err.write(traceback.format_exc())
            exit_code = 1

        # We also need to catch argparse sys.exit(2)
        return Result(exit_code, out.getvalue(), err.getvalue())


from imednet import cli
from imednet.errors import ApiError
from imednet.integrations import export as export_mod
from imednet.models.jobs import JobStatus


@pytest.fixture(autouse=True)
def reload_cli():
    """Ensure cli module is fresh and has all original commands bound to app."""
    importlib.reload(cli)
    yield
    importlib.reload(cli)


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set required environment variables for each test."""
    monkeypatch.setenv("IMEDNET_API_KEY", "key")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "secret")
    monkeypatch.delenv("IMEDNET_HIGH_CONTRAST", raising=False)


@pytest.fixture
def runner() -> CliRunner:
    """Helper function to runner."""
    return CliRunner()


@pytest.fixture
def sdk(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Provide a mocked SDK and patch get_sdk."""
    mock_sdk = MagicMock()
    # Patch the source of get_sdk used by decorators
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", MagicMock(return_value=mock_sdk))
    return mock_sdk


def test_missing_env_vars(runner: CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that missing env vars."""
    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
    result = runner.invoke(cli.app, ["studies", "list"])
    assert result.exit_code == 1
    assert "IMEDNET_API_KEY" in result.stderr
    assert result.stdout == ""


def test_studies_list_success(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that studies list success."""
    obj = MagicMock()
    obj.study_key = "study1"
    obj.study_name = "Study One"
    obj.study_type = "Type"
    obj.sponsor_key = "Sponsor"
    sdk.studies.list.return_value = [obj]
    result = runner.invoke(cli.app, ["studies", "list"])
    assert result.exit_code == 0
    sdk.studies.list.assert_called_once_with()
    assert "study1" in result.stdout


def test_studies_list_api_error(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that studies list api error."""
    sdk.studies.list.side_effect = ApiError("boom")
    result = runner.invoke(cli.app, ["studies", "list"])
    assert result.exit_code == 1
    assert "API Error" in result.stderr
    assert "API Error" not in result.stdout


def test_sdk_closed_after_command(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that sdk closed after command."""
    sdk.studies.list.return_value = []
    result = runner.invoke(cli.app, ["studies", "list"])
    assert result.exit_code == 0
    sdk.close.assert_called_once()


def test_multiple_invocations_close_sdk(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that multiple invocations close sdk."""
    sdk.studies.list.return_value = []
    first = runner.invoke(cli.app, ["studies", "list"])
    second = runner.invoke(cli.app, ["studies", "list"])
    assert first.exit_code == 0
    assert second.exit_code == 0
    assert sdk.close.call_count == 2


def test_sites_list_success(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that sites list success."""
    obj = MagicMock()
    obj.site_id = "site1"
    obj.site_name = "Site One"
    obj.site_enrollment_status = "Active"
    sdk.sites.list.return_value = [obj]
    result = runner.invoke(cli.app, ["sites", "list", "STUDY"])
    assert result.exit_code == 0
    sdk.sites.list.assert_called_once_with("STUDY")
    assert "site1" in result.stdout


def test_sites_list_missing_argument(runner: CliRunner) -> None:
    """Test that sites list missing argument."""
    result = runner.invoke(cli.app, ["sites", "list"])
    assert result.exit_code != 0


def test_sites_list_api_error(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that sites list api error."""
    sdk.sites.list.side_effect = ApiError("fail")
    result = runner.invoke(cli.app, ["sites", "list", "STUDY"])
    assert result.exit_code == 1
    assert "API Error" in result.stderr
    assert "API Error" not in result.stdout


def test_subjects_list_success(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that subjects list success."""
    mock_subject = MagicMock()
    mock_subject.subject_key = "S1"
    mock_subject.subject_status = "Screened"
    mock_subject.site_name = "Site 1"
    mock_subject.enrollment_start_date = datetime(2023, 1, 1)
    mock_subject.keywords = [MagicMock(keyword_name="Diabetes")]

    sdk.subjects.list.return_value = [mock_subject]
    result = runner.invoke(
        cli.app,
        ["subjects", "list", "STUDY", "--filter", "subject_status=Screened"],
    )
    assert result.exit_code == 0
    sdk.subjects.list.assert_called_once_with("STUDY", subject_status="Screened")
    assert "S1" in result.stdout
    assert "Diabetes" in result.stdout


def test_subjects_list_invalid_filter(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that subjects list invalid filter."""
    result = runner.invoke(cli.app, ["subjects", "list", "STUDY", "--filter", "badfilter"])
    assert result.exit_code == 1
    assert "Invalid filter format" in result.stderr
    assert result.stdout == ""
    sdk.subjects.list.assert_not_called()


def test_subjects_list_api_error(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that subjects list api error."""
    sdk.subjects.list.side_effect = ApiError("boom")
    result = runner.invoke(cli.app, ["subjects", "list", "STUDY"])
    assert result.exit_code == 1
    assert "API Error" in result.stderr
    assert "API Error" not in result.stdout


def test_users_list_default_inactive_false(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that users list defaults to include_inactive=False."""
    mock_user = MagicMock()
    mock_user.user_id = "U1"
    mock_user.name = "John Doe"
    mock_user.login = "jdoe"
    mock_user.email = "jdoe@example.com"
    mock_user.status = "active"
    mock_role = MagicMock()
    mock_role.name = "Auditor"
    mock_user.roles = [mock_role]
    sdk.users.list.return_value = [mock_user]

    result = runner.invoke(cli.app, ["users", "list", "STUDY"])
    assert result.exit_code == 0
    sdk.users.list.assert_called_once_with("STUDY", include_inactive=False)
    assert "U1" in result.stdout
    assert "John Doe" in result.stdout
    assert "Auditor" in result.stdout


def test_users_list_include_inactive_flag(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that users list forwards include_inactive=True with --include-inactive."""
    mock_active = MagicMock()
    mock_active.user_id = "U1"
    mock_active.name = "Active User"
    mock_active.login = "active_u"
    mock_active.email = "active@example.com"
    mock_active.status = "active"
    mock_active.roles = []

    mock_inactive = MagicMock()
    mock_inactive.user_id = "U2"
    mock_inactive.name = "Inactive User"
    mock_inactive.login = "inactive_u"
    mock_inactive.email = "inactive@example.com"
    mock_inactive.user_active_in_study = False
    mock_inactive.status = None
    mock_inactive.roles = []

    sdk.users.list.return_value = [mock_active, mock_inactive]

    result = runner.invoke(cli.app, ["users", "list", "STUDY", "--include-inactive"])
    assert result.exit_code == 0
    sdk.users.list.assert_called_once_with("STUDY", include_inactive=True)
    assert "U1" in result.stdout
    assert "U2" in result.stdout
    assert "Inactive User" in result.stdout


def test_users_list_missing_study_key(runner: CliRunner) -> None:
    """Test that users list requires a study key."""
    result = runner.invoke(cli.app, ["users", "list"])
    assert result.exit_code != 0


def test_users_list_api_error(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that users list handles API errors."""
    sdk.users.list.side_effect = ApiError("user api error")
    result = runner.invoke(cli.app, ["users", "list", "STUDY"])
    assert result.exit_code == 1
    assert "API Error" in result.stderr


def test_users_list_empty(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that users list handles empty results."""
    sdk.users.list.return_value = []
    result = runner.invoke(cli.app, ["users", "list", "STUDY"])
    assert result.exit_code == 0
    assert "No users found" in result.stdout


def test_users_list_dict_and_fallbacks(runner: CliRunner, sdk: MagicMock) -> None:
    """Test users list with dict objects, fallbacks, and string roles."""
    dict_user_1 = {
        "userId": "U10",
        "firstName": "Alice",
        "lastName": "Smith",
        "login": "asmith",
        "email": "alice@example.com",
        "userActiveInStudy": True,
        "roles": [{"name": "Admin"}, "Reviewer"],
    }
    dict_user_2 = {
        "userId": "U11",
        "login": "single_role",
        "email": "single@example.com",
        "status": "active",
        "roles": "LeadAuditor",
    }
    sdk.users.list.return_value = [dict_user_1, dict_user_2]
    result = runner.invoke(cli.app, ["users", "list", "STUDY"])
    assert result.exit_code == 0
    assert "Alice Smith" in result.stdout
    assert "Admin, Reviewer" in result.stdout
    assert "LeadAuditor" in result.stdout


def test_users_list_real_model_validation_and_rendering(runner: CliRunner, sdk: MagicMock) -> None:
    """Test users list with real User and Role models validated from synthetic API payloads."""
    from imednet.models.users import Role, User

    # User 1: Active with full name, validated Role instances
    user1 = User.model_validate(
        {
            "userId": "USR-101",
            "firstName": "Alice",
            "lastName": "Smith",
            "login": "asmith",
            "email": "alice@example.com",
            "userActiveInStudy": True,
            "roles": [Role.model_validate({"roleId": "R1", "name": "Principal Investigator"})],
        }
    )

    # User 2: Inactive with single name and multiple dict roles
    user2 = User.model_validate(
        {
            "userId": "USR-102",
            "firstName": "Bob",
            "lastName": None,
            "login": "bsmith",
            "email": "bob@example.com",
            "userActiveInStudy": False,
            "roles": [
                {"roleId": "R2", "name": "Data Coordinator"},
                {"roleId": "R3", "name": "Monitor"},
            ],
        }
    )

    # User 3: Null status (neither status nor userActiveInStudy), missing names (None), empty roles
    user3 = User.model_validate(
        {
            "userId": "USR-103",
            "firstName": None,
            "lastName": None,
            "login": "system_admin",
            "email": "admin@example.com",
            "userActiveInStudy": None,
            "roles": [],
        }
    )

    sdk.users.list.return_value = [user1, user2, user3]
    result = runner.invoke(cli.app, ["users", "list", "STUDY", "--include-inactive"])
    assert result.exit_code == 0
    sdk.users.list.assert_called_once_with("STUDY", include_inactive=True)

    # Assert rendered cells in tabular output
    assert "USR-101" in result.stdout
    assert "Alice Smith" in result.stdout
    assert "Principal Investigator" in result.stdout
    assert "active" in result.stdout

    assert "USR-102" in result.stdout
    assert "Bob" in result.stdout
    assert "Data Coordinator, Monitor" in result.stdout
    assert "inactive" in result.stdout

    assert "USR-103" in result.stdout
    assert "system_admin" in result.stdout


def test_codings_list_dict_items(runner: CliRunner, sdk: MagicMock) -> None:
    """Test codings list with dict items."""
    dict_coding = {
        "codingId": "C_DICT",
        "dictionaryName": "WHO-DD",
        "dictionaryVersion": "2023",
        "variable": "CMTRT",
        "value": "Aspirin",
        "code": "000001",
    }
    sdk.codings.list.return_value = [dict_coding]
    result = runner.invoke(cli.app, ["codings", "list", "STUDY"])
    assert result.exit_code == 0
    assert "C_DICT" in result.stdout
    assert "WHO-DD" in result.stdout


def test_codings_list_success(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that codings list succeeds with filter forwarding."""
    mock_coding = MagicMock()
    mock_coding.coding_id = "COD1"
    mock_coding.dictionary_name = "MedDRA"
    mock_coding.dictionary_version = "25.0"
    mock_coding.variable = "AETERM"
    mock_coding.value = "Headache"
    mock_coding.code = "10019211"
    sdk.codings.list.return_value = [mock_coding]

    result = runner.invoke(
        cli.app,
        ["codings", "list", "STUDY", "-f", "dictionaryName=MedDRA"],
    )
    assert result.exit_code == 0
    sdk.codings.list.assert_called_once_with("STUDY", dictionaryName="MedDRA")
    assert "COD1" in result.stdout
    assert "MedDRA" in result.stdout
    assert "Headache" in result.stdout


def test_codings_list_repeatable_filter(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that codings list forwards multiple repeatable filters."""
    sdk.codings.list.return_value = []
    result = runner.invoke(
        cli.app,
        [
            "codings",
            "list",
            "STUDY",
            "-f",
            "dictionaryName=MedDRA",
            "--filter",
            "variable=AETERM",
        ],
    )
    assert result.exit_code == 0
    sdk.codings.list.assert_called_once_with("STUDY", dictionaryName="MedDRA", variable="AETERM")


def test_codings_list_real_model_validation_and_rendering(
    runner: CliRunner, sdk: MagicMock
) -> None:
    """Test codings list with real Coding models validated from synthetic API payloads."""
    from imednet.models.codings import Coding

    coding1 = Coding.model_validate(
        {
            "codingId": 1001,
            "dictionaryName": "MedDRA",
            "dictionaryVersion": "26.1",
            "variable": "AETERM",
            "value": "Headache",
            "code": "10019211",
        }
    )
    coding2 = Coding.model_validate(
        {
            "codingId": 1002,
            "dictionaryName": "WHODrug",
            "dictionaryVersion": "2024Q1",
            "variable": "CMTRT",
            "value": "Paracetamol",
            "code": "000123",
        }
    )

    sdk.codings.list.return_value = [coding1, coding2]
    result = runner.invoke(
        cli.app,
        ["codings", "list", "STUDY", "-f", "dictionaryName=MedDRA", "-f", "variable=AETERM"],
    )
    assert result.exit_code == 0
    sdk.codings.list.assert_called_once_with("STUDY", dictionaryName="MedDRA", variable="AETERM")

    # Assert rendered cells in tabular output
    assert "1001" in result.stdout
    assert "MedDRA" in result.stdout
    assert "26.1" in result.stdout
    assert "AETERM" in result.stdout
    assert "Headache" in result.stdout
    assert "10019211" in result.stdout

    assert "1002" in result.stdout
    assert "WHODrug" in result.stdout


def test_codings_list_invalid_filter(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that codings list rejects invalid filter format with exit code 1."""
    result = runner.invoke(cli.app, ["codings", "list", "STUDY", "--filter", "invalid_syntax"])
    assert result.exit_code == 1
    assert "Invalid filter format" in result.stderr
    assert result.stdout == ""
    sdk.codings.list.assert_not_called()


def test_codings_list_missing_study_key(runner: CliRunner) -> None:
    """Test that codings list requires a study key."""
    result = runner.invoke(cli.app, ["codings", "list"])
    assert result.exit_code != 0


def test_codings_list_api_error(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that codings list handles API errors."""
    sdk.codings.list.side_effect = ApiError("coding api error")
    result = runner.invoke(cli.app, ["codings", "list", "STUDY"])
    assert result.exit_code == 1
    assert "API Error" in result.stderr


def test_codings_list_empty(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that codings list handles empty results."""
    sdk.codings.list.return_value = []
    result = runner.invoke(cli.app, ["codings", "list", "STUDY"])
    assert result.exit_code == 0
    assert "No codings found" in result.stdout


def test_extract_records_calls_workflow(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that extract records calls workflow."""
    workflow = MagicMock()
    monkeypatch.setattr(
        "imednet_workflows.cli.DataExtractionWorkflow", MagicMock(return_value=workflow)
    )
    workflow.extract_records_by_criteria.return_value = [1]
    result = runner.invoke(
        cli.app,
        ["workflows", "extract-records", "STUDY", "--record-filter", "form_key=DEMOG"],
    )
    assert result.exit_code == 0
    workflow.extract_records_by_criteria.assert_called_once_with(
        study_key="STUDY",
        record_filter={"form_key": "DEMOG"},
        subject_filter=None,
        visit_filter=None,
    )


def test_extract_records_api_error(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI surfaces workflow errors."""
    workflow = MagicMock()
    workflow.extract_records_by_criteria.side_effect = ApiError("fail")
    monkeypatch.setattr(
        "imednet_workflows.cli.DataExtractionWorkflow", MagicMock(return_value=workflow)
    )
    result = runner.invoke(cli.app, ["workflows", "extract-records", "STUDY"])
    assert result.exit_code == 1
    assert "API Error" in result.stderr
    assert "API Error" not in result.stdout


def test_records_list_success(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that records list success."""
    rec = MagicMock()
    rec.record_id = 1
    rec.subject_key = "S1"
    rec.form_key = "F1"
    rec.record_status = "Active"
    rec.date_created = "2023-01-01"
    sdk.records.list.return_value = [rec]
    result = runner.invoke(cli.app, ["records", "list", "STUDY"])
    assert result.exit_code == 0
    sdk.records.list.assert_called_once_with("STUDY")
    assert "S1" in result.stdout


def test_records_list_output_csv(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test that records list output csv."""
    rec = MagicMock()
    rec.model_dump.return_value = {"recordId": 1}
    sdk.records.list.return_value = [rec]
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli.app, ["records", "list", "STUDY", "--output", "csv"])
    assert result.exit_code == 0
    assert os.path.exists("records.csv")
    sdk.records.list.assert_called_once_with("STUDY")


def test_records_list_output_json(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test that records list output json."""
    rec = MagicMock()
    rec.model_dump.return_value = {"recordId": 1}
    sdk.records.list.return_value = [rec]
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli.app, ["records", "list", "STUDY", "--output", "json"])
    assert result.exit_code == 0
    assert os.path.exists("records.json")
    sdk.records.list.assert_called_once_with("STUDY")


def test_records_list_no_records(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that records list no records."""
    sdk.records.list.return_value = []
    result = runner.invoke(cli.app, ["records", "list", "STUDY"])
    assert result.exit_code == 0
    assert "No records found." in result.stdout
    sdk.records.list.assert_called_once_with("STUDY")


def test_records_list_invalid_output(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that records list invalid output."""
    result = runner.invoke(cli.app, ["records", "list", "STUDY", "--output", "txt"])
    assert result.exit_code == 1
    assert "Invalid output format" in result.stderr
    assert result.stdout == ""
    sdk.records.list.assert_not_called()


def test_records_list_api_error(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that records list api error."""
    sdk.records.list.side_effect = ApiError("oops")
    result = runner.invoke(cli.app, ["records", "list", "STUDY"])
    assert result.exit_code == 1
    assert "API Error" in result.stderr
    assert "API Error" not in result.stdout


def test_export_parquet_calls_helper(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that export parquet calls helper."""
    func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_parquet", func)
    monkeypatch.setattr(cli, "export_to_parquet", export_mod.export_to_parquet)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    result = runner.invoke(cli.app, ["export", "parquet", "STUDY", "out.parquet"])
    assert result.exit_code == 0
    func.assert_called_once_with(sdk, "STUDY", "out.parquet", use_labels_as_columns=False)


def test_export_csv_calls_helper(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that export csv calls helper."""
    func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_csv", func)
    monkeypatch.setattr(cli, "export_to_csv", export_mod.export_to_csv)
    result = runner.invoke(cli.app, ["export", "csv", "STUDY", "out.csv"])
    assert result.exit_code == 0
    func.assert_called_once_with(sdk, "STUDY", "out.csv", use_labels_as_columns=False)


def test_export_excel_calls_helper(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that export excel calls helper."""
    func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_excel", func)
    monkeypatch.setattr(cli, "export_to_excel", export_mod.export_to_excel)
    result = runner.invoke(cli.app, ["export", "excel", "STUDY", "out.xlsx"])
    assert result.exit_code == 0
    func.assert_called_once_with(sdk, "STUDY", "out.xlsx", use_labels_as_columns=False)


def test_export_json_calls_helper(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that export json calls helper."""
    func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_json", func)
    monkeypatch.setattr(cli, "export_to_json", export_mod.export_to_json)
    result = runner.invoke(cli.app, ["export", "json", "STUDY", "out.json"])
    assert result.exit_code == 0
    func.assert_called_once_with(
        sdk, "STUDY", "out.json", use_labels_as_columns=False, hierarchical=False
    )


def test_export_duckdb_calls_helper(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that export duckdb calls helper."""
    func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_duckdb", func)
    monkeypatch.setattr(cli, "export_to_duckdb", export_mod.export_to_duckdb)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    result = runner.invoke(
        cli.app,
        [
            "export",
            "duckdb",
            "STUDY",
            "study_records",
            "out.duckdb",
            "--vars",
            "A,B",
            "--forms",
            "1,2",
            "--use-labels",
        ],
    )
    assert result.exit_code == 0
    func.assert_called_once_with(
        sdk,
        "STUDY",
        "out.duckdb",
        "study_records",
        use_labels_as_columns=True,
        variable_whitelist=["A", "B"],
        form_whitelist=[1, 2],
    )


def test_export_duckdb_help(runner: CliRunner) -> None:
    """Test that export duckdb help."""
    result = runner.invoke(cli.app, ["export", "duckdb", "--help"])
    assert result.exit_code == 0
    assert "The key identifying the study" in result.stdout
    assert "table_name" in result.stdout
    assert "db_path" in result.stdout
    assert "vars" in result.stdout
    assert "forms" in result.stdout
    assert "labels" in result.stdout


def test_export_sql_calls_helper_non_sqlite(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that export sql calls helper non sqlite."""
    func = MagicMock()
    form_func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_sql", func)
    monkeypatch.setattr(export_mod, "export_to_sql_by_form", form_func)
    monkeypatch.setattr(cli, "export_to_sql", export_mod.export_to_sql)
    monkeypatch.setattr(cli, "export_to_sql_by_form", export_mod.export_to_sql_by_form)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    engine = MagicMock()
    engine.dialect.name = "postgres"
    sa_module = ModuleType("sqlalchemy")
    sa_module.create_engine = MagicMock(return_value=engine)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sqlalchemy", sa_module)
    result = runner.invoke(
        cli.app,
        [
            "export",
            "sql",
            "STUDY",
            "table",
            "postgresql://",
            "--vars",
            "A,B",
            "--forms",
            "1,2",
        ],
    )
    assert result.exit_code == 0
    func.assert_called_once_with(
        sdk,
        "STUDY",
        "table",
        "postgresql://",
        variable_whitelist=["A", "B"],
        form_whitelist=[1, 2],
    )


def test_export_sql_sqlite_uses_by_form(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that export sql sqlite uses by form."""
    form_func = MagicMock()
    sql_func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_sql_by_form", form_func)
    monkeypatch.setattr(export_mod, "export_to_sql", sql_func)
    monkeypatch.setattr(cli, "export_to_sql_by_form", export_mod.export_to_sql_by_form)
    monkeypatch.setattr(cli, "export_to_sql", export_mod.export_to_sql)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    engine = MagicMock()
    engine.dialect.name = "sqlite"
    sa_module = ModuleType("sqlalchemy")
    sa_module.create_engine = MagicMock(return_value=engine)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sqlalchemy", sa_module)
    result = runner.invoke(
        cli.app,
        [
            "export",
            "sql",
            "STUDY",
            "table",
            "sqlite://",
            "--vars",
            "A",
            "--forms",
            "10",
        ],
    )
    assert result.exit_code == 0
    form_func.assert_called_once_with(
        sdk,
        "STUDY",
        "sqlite://",
        variable_whitelist=["A"],
        form_whitelist=[10],
    )


def test_export_sql_sqlite_single_table(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that export sql sqlite single table."""
    form_func = MagicMock()
    single = ["--single-table"]
    sql_func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_sql_by_form", form_func)
    monkeypatch.setattr(export_mod, "export_to_sql", sql_func)
    monkeypatch.setattr(cli, "export_to_sql_by_form", export_mod.export_to_sql_by_form)
    monkeypatch.setattr(cli, "export_to_sql", export_mod.export_to_sql)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    engine = MagicMock()
    engine.dialect.name = "sqlite"
    sa_module = ModuleType("sqlalchemy")
    sa_module.create_engine = MagicMock(return_value=engine)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sqlalchemy", sa_module)
    result = runner.invoke(
        cli.app,
        ["export", "sql", "STUDY", "table", "sqlite://", "--vars", "V1", "--forms", "5", *single],
    )
    assert result.exit_code == 0
    sql_func.assert_called_once_with(
        sdk,
        "STUDY",
        "table",
        "sqlite://",
        variable_whitelist=["V1"],
        form_whitelist=[5],
    )
    form_func.assert_not_called()


def test_export_sql_long_format(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that export sql long format."""
    long_func = MagicMock()
    form_func = MagicMock()
    sql_func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_long_sql", long_func)
    monkeypatch.setattr(export_mod, "export_to_sql_by_form", form_func)
    monkeypatch.setattr(export_mod, "export_to_sql", sql_func)
    monkeypatch.setattr(cli, "export_to_long_sql", export_mod.export_to_long_sql)
    monkeypatch.setattr(cli, "export_to_sql_by_form", export_mod.export_to_sql_by_form)
    monkeypatch.setattr(cli, "export_to_sql", export_mod.export_to_sql)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    engine = MagicMock()
    engine.dialect.name = "sqlite"
    sa_module = ModuleType("sqlalchemy")
    sa_module.create_engine = MagicMock(return_value=engine)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sqlalchemy", sa_module)
    result = runner.invoke(
        cli.app,
        ["export", "sql", "STUDY", "table", "sqlite://", "--long-format"],
    )
    assert result.exit_code == 0
    long_func.assert_called_once_with(sdk, "STUDY", "table", "sqlite://")
    sql_func.assert_not_called()
    form_func.assert_not_called()


def test_export_sql_long_format_overrides_single(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that export sql long format overrides single."""
    long_func = MagicMock()
    form_func = MagicMock()
    sql_func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_long_sql", long_func)
    monkeypatch.setattr(export_mod, "export_to_sql_by_form", form_func)
    monkeypatch.setattr(export_mod, "export_to_sql", sql_func)
    monkeypatch.setattr(cli, "export_to_long_sql", export_mod.export_to_long_sql)
    monkeypatch.setattr(cli, "export_to_sql_by_form", export_mod.export_to_sql_by_form)
    monkeypatch.setattr(cli, "export_to_sql", export_mod.export_to_sql)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    engine = MagicMock()
    engine.dialect.name = "postgres"
    sa_module = ModuleType("sqlalchemy")
    sa_module.create_engine = MagicMock(return_value=engine)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sqlalchemy", sa_module)
    result = runner.invoke(
        cli.app,
        [
            "export",
            "sql",
            "STUDY",
            "tbl",
            "postgresql://",
            "--single-table",
            "--long-format",
        ],
    )
    assert result.exit_code == 0
    long_func.assert_called_once_with(sdk, "STUDY", "tbl", "postgresql://")
    sql_func.assert_not_called()
    form_func.assert_not_called()


def test_export_parquet_missing_pyarrow(runner: CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that export parquet missing pyarrow."""
    original_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str) -> object | None:
        """Helper function to fake find spec."""
        if name == "pyarrow":
            return None
        return original_find_spec(name)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    result = runner.invoke(cli.app, ["export", "parquet", "STUDY", "out.parquet"])
    assert result.exit_code == 1
    assert "pyarrow is required" in result.stderr
    assert result.stdout == ""


def test_export_csv_missing_pandas(runner: CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that export csv missing pandas prints an actionable install hint."""
    original_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str) -> object | None:
        """Helper function to fake find spec."""
        if name == "pandas":
            return None
        return original_find_spec(name)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    result = runner.invoke(cli.app, ["--simulation", "export", "csv", "STUDY", "out.csv"])
    assert result.exit_code == 1
    assert "pandas is required for CSV export" in result.stderr
    assert 'pip install "imednet[export]"' in result.stderr
    assert "Unexpected error:" not in result.stderr
    assert result.stdout == ""


def test_export_excel_missing_dependencies(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that export excel missing openpyxl prints an actionable install hint."""
    original_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str) -> object | None:
        """Helper function to fake find spec."""
        if name == "openpyxl":
            return None
        return original_find_spec(name)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    result = runner.invoke(cli.app, ["--simulation", "export", "excel", "STUDY", "out.xlsx"])
    assert result.exit_code == 1
    assert "pandas and openpyxl are required for Excel export" in result.stderr
    assert 'pip install "imednet[export]"' in result.stderr
    assert "Unexpected error:" not in result.stderr
    assert result.stdout == ""


def test_export_sql_missing_sqlalchemy(runner: CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that export sql missing sqlalchemy."""
    original_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str) -> object | None:
        """Helper function to fake find spec."""
        if name == "sqlalchemy":
            return None
        return original_find_spec(name)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    result = runner.invoke(
        cli.app,
        ["export", "sql", "STUDY", "table", "sqlite://"],
    )
    assert result.exit_code == 1
    assert "SQLAlchemy is required" in result.stderr
    assert 'pip install "imednet[export]"' in result.stderr
    assert "Unexpected error:" not in result.stderr
    assert result.stdout == ""


def test_export_json_missing_mapper_plugin(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that export json missing RecordMapper plugin prints a clean dependency error."""
    import importlib.metadata

    monkeypatch.setattr(importlib.metadata, "entry_points", lambda **_kwargs: [])
    result = runner.invoke(cli.app, ["--simulation", "export", "json", "STUDY", "out.json"])
    assert result.exit_code == 1
    assert "Dependency Error:" in result.stderr
    assert 'pip install "imednet[export]"' in result.stderr
    assert "imednet-workflows" in result.stderr
    assert "Unexpected error:" not in result.stderr
    assert result.stdout == ""


def test_export_duckdb_missing_dependency(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that export duckdb missing dependency."""
    original_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str) -> object | None:
        """Helper function to fake find spec."""
        if name == "duckdb":
            return None
        return original_find_spec(name)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    result = runner.invoke(
        cli.app,
        ["export", "duckdb", "STUDY", "table", "out.duckdb"],
    )
    assert result.exit_code == 1
    assert "imednet[duckdb]" in result.stderr
    assert result.stdout == ""


def test_subject_data_calls_workflow(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that subject data calls workflow."""
    workflow = MagicMock()
    monkeypatch.setattr(
        "imednet_workflows.cli.SubjectDataWorkflow", MagicMock(return_value=workflow)
    )
    workflow.get_all_subject_data.return_value = MagicMock()
    result = runner.invoke(cli.app, ["subject-data", "STUDY", "SUBJ"])
    assert result.exit_code == 0
    workflow.get_all_subject_data.assert_called_once_with("STUDY", "SUBJ")


def test_sync_worker_once_command(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that sync worker once command."""
    worker = MagicMock()
    worker.run_once.return_value = 42
    loader_cls = MagicMock()
    monkeypatch.setattr("imednet_workflows.cached_loader.CachedRecordsLoader", loader_cls)
    monkeypatch.setattr("imednet_workflows.cli.SyncWorker", MagicMock(return_value=worker))

    result = runner.invoke(
        cli.app, ["workflows", "sync-worker", "STUDY", "--interval", "5", "--once"]
    )

    assert result.exit_code == 0
    loader_cls.assert_called_once_with(sdk)
    worker.run_once.assert_called_once_with()
    assert "Synced 42 cached records" in result.stdout


def test_sync_worker_command_handles_keyboard_interrupt(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that sync worker command handles keyboard interrupt."""
    worker = MagicMock()
    worker.run_forever.side_effect = KeyboardInterrupt()
    loader_cls = MagicMock()
    monkeypatch.setattr("imednet_workflows.cached_loader.CachedRecordsLoader", loader_cls)
    monkeypatch.setattr("imednet_workflows.cli.SyncWorker", MagicMock(return_value=worker))

    result = runner.invoke(cli.app, ["workflows", "sync-worker", "STUDY", "--interval", "1"])

    assert result.exit_code == 0
    loader_cls.assert_called_once_with(sdk)
    worker.stop.assert_called_once_with()
    assert "Sync worker termination requested. Exiting cleanly." in result.stdout


def test_sync_worker_command_exits_nonzero_when_worker_fails(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that sync-worker exits with code 1 when worker stops in FAILED state."""
    from imednet_workflows.sync_worker import SyncWorkerState

    worker = MagicMock()
    worker.state = SyncWorkerState.FAILED
    worker.consecutive_failures = 3
    worker.max_consecutive_failures = 3
    worker.last_error = RuntimeError("upstream unavailable")
    loader_cls = MagicMock()
    monkeypatch.setattr("imednet_workflows.cached_loader.CachedRecordsLoader", loader_cls)
    monkeypatch.setattr("imednet_workflows.cli.SyncWorker", MagicMock(return_value=worker))

    result = runner.invoke(cli.app, ["workflows", "sync-worker", "STUDY", "--interval", "1"])

    assert result.exit_code == 1
    assert (
        "Sync worker failed after 3/3 consecutive failures: upstream unavailable" in result.stderr
    )


def test_queries_list_success(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that queries list renders annotation ID, status, and colorizes answered queries."""
    from imednet.models.queries import Query, QueryComment, QueryStatus

    query = Query(
        annotationId=701,
        studyKey="STUDY",
        subjectId=201,
        subjectKey="S1",
        recordId=601,
        variable="V1",
        annotationType="Query",
        description="Q1",
        dateCreated="2023-01-01",
        status=QueryStatus.ANSWERED,
        queryComments=[QueryComment(sequence=1, closed=False, comment="Site answered")],
    )
    sdk.queries.list.return_value = [query]
    result = runner.invoke(cli.app, ["queries", "list", "STUDY"])
    assert result.exit_code == 0
    sdk.queries.list.assert_called_once_with("STUDY")
    assert "Found 1 queries:" in result.stdout
    assert "Annotation ID" in result.stdout
    assert "Status" in result.stdout
    assert "Subject Key" in result.stdout
    assert "Variable" in result.stdout
    assert "Annotation Type" in result.stdout
    assert "Description" in result.stdout
    assert "Date Created" in result.stdout
    assert "701" in result.stdout
    assert "ANSWERED" in result.stdout
    assert "Q1" in result.stdout

    # Verify TTY ANSI color on ANSWERED status and JSON envelope preservation
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("IMEDNET_HIGH_CONTRAST", raising=False)
    tty_res = runner.invoke(cli.app, ["queries", "list", "STUDY", "--no-interactive"], tty=True)
    assert tty_res.exit_code == 0
    assert "\x1b[33mANSWERED\x1b[0m" in tty_res.stdout

    json_res = runner.invoke(cli.app, ["queries", "list", "STUDY", "--format", "json"])
    assert json_res.exit_code == 0
    payload = json.loads(json_res.stdout)
    assert payload["resource"] == "queries"
    assert payload["count"] == 1
    assert payload["items"][0]["annotationId"] == 701
    assert "status" not in payload["items"][0]
    assert payload["items"][0]["queryComments"][0]["comment"] == "Site answered"


def test_queries_list_empty(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that queries list empty."""
    sdk.queries.list.return_value = []
    result = runner.invoke(cli.app, ["queries", "list", "STUDY"])
    assert result.exit_code == 0
    assert "No queries found." in result.stdout


def test_variables_list_success(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that variables list surfaces form_key while preserving form_name in JSON."""
    from imednet.models.variables import Variable

    var = Variable(
        studyKey="STUDY",
        variableId=801,
        variableOid="VAR-OID-801",
        variableName="V1",
        label="Var 1",
        variableType="Text",
        formId=301,
        formKey="F_DM",
        formName="Demographics",
        disabled=False,
    )
    sdk.variables.list.return_value = [var]
    result = runner.invoke(cli.app, ["variables", "list", "STUDY"])
    assert result.exit_code == 0
    sdk.variables.list.assert_called_once_with("STUDY")
    assert "Found 1 variables:" in result.stdout
    assert "Variable Name" in result.stdout
    assert "Label" in result.stdout
    assert "Variable Type" in result.stdout
    assert "Form Key" in result.stdout
    assert "Form Name" not in result.stdout
    assert "Disabled" in result.stdout
    assert "V1" in result.stdout
    assert "F_DM" in result.stdout

    json_res = runner.invoke(cli.app, ["variables", "list", "STUDY", "--format", "json"])
    assert json_res.exit_code == 0
    payload = json.loads(json_res.stdout)
    assert payload["resource"] == "variables"
    assert payload["items"][0]["formKey"] == "F_DM"
    assert payload["items"][0]["formName"] == "Demographics"


def test_variables_list_empty(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that variables list empty."""
    sdk.variables.list.return_value = []
    result = runner.invoke(cli.app, ["variables", "list", "STUDY"])
    assert result.exit_code == 0
    assert "No variables found." in result.stdout


def test_record_revisions_list_success(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that record-revisions list curates 7 audit summary columns while keeping 19 details and JSON."""
    from unittest.mock import patch

    from tests.unit.cli.test_interactive_grid import MockWindow

    from imednet.cli.utils.grid import InteractiveDataGrid
    from imednet.models.record_revisions import RecordRevision

    rev = RecordRevision(
        studyKey="STUDY",
        recordRevisionId=5001,
        recordId=101,
        recordRevision=2,
        dataRevision=1,
        recordStatus="Complete",
        subjectId=201,
        subjectKey="SUBJ-001",
        siteId=10,
        formKey="F_VS",
        intervalId=501,
        deleted=False,
        dateCreated="2026-01-15",
        reasonForChange="Corrected systolic BP",
        recordOid="REC-OID-101",
        role="Investigator",
        subjectOid="SUBJ-OID-201",
        user="dr_smith",
        lastUpdated="2026-01-16",
    )
    sdk.record_revisions.list.return_value = [rev]
    result = runner.invoke(cli.app, ["record-revisions", "list", "STUDY"])
    assert result.exit_code == 0
    sdk.record_revisions.list.assert_called_once_with("STUDY")
    assert "Found 1 record revisions:" in result.stdout
    header_line = result.stdout.splitlines()[1]
    headers = [h.strip() for h in header_line.split("|")]
    assert headers == [
        "Record Revision ID",
        "Record ID",
        "Subject Key",
        "Form Key",
        "User",
        "Reason For Change",
        "Date Created",
    ]
    assert "5001" in result.stdout
    assert "SUBJ-001" in result.stdout
    assert "F_VS" in result.stdout
    assert "dr_smith" in result.stdout
    assert "Corrected systolic BP" in result.stdout
    assert "REC-OID-101" not in result.stdout

    # Verify interactive grid receives projected 7-field row and full 19-attribute RecordRevision in details
    monkeypatch.setattr("imednet.cli.utils.grid.is_interactive_terminal", lambda: True)
    with patch("imednet.cli.utils.grid.run_interactive_grid", return_value=True) as mock_grid:
        interactive_res = runner.invoke(cli.app, ["record-revisions", "list", "STUDY"])
        assert interactive_res.exit_code == 0
        mock_grid.assert_called_once()
        _, grid_kwargs = mock_grid.call_args
        assert len(grid_kwargs["fields"]) == 7
        assert grid_kwargs["details"] == [rev]

        win = MockWindow(height=40, width=100)
        grid = InteractiveDataGrid(
            win,
            items=grid_kwargs["items"],
            fields=grid_kwargs["fields"],
            label=grid_kwargs["label"],
            details=grid_kwargs["details"],
        )
        panel_lines = "\n".join(line for line, _ in grid._build_side_panel_lines(content_w=40))
        assert len(rev.model_dump()) == 19
        assert "Record Revision ID: 5001" in panel_lines
        assert "Record OID: REC-OID-101" in panel_lines
        assert "Subject OID: SUBJ-OID-201" in panel_lines
        assert "Data Revision: 1" in panel_lines
        assert "Last Updated: 2026-01-16" in panel_lines

    # Verify --format json still serializes all 19 model fields
    json_res = runner.invoke(cli.app, ["record-revisions", "list", "STUDY", "--format", "json"])
    assert json_res.exit_code == 0
    payload = json.loads(json_res.stdout)
    assert payload["resource"] == "record_revisions"
    assert payload["count"] == 1
    assert payload["items"][0]["recordRevisionId"] == 5001
    assert payload["items"][0]["recordOid"] == "REC-OID-101"
    assert payload["items"][0]["subjectOid"] == "SUBJ-OID-201"
    assert len(payload["items"][0]) == 19


def test_record_revisions_list_empty(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that record revisions list empty."""
    sdk.record_revisions.list.return_value = []
    result = runner.invoke(cli.app, ["record-revisions", "list", "STUDY"])
    assert result.exit_code == 0
    assert "No record revisions found." in result.stdout


def test_jobs_status_success(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that jobs status outputs formatted table headers and six upstream fields."""
    job = JobStatus(
        batchId="BATCH123",
        jobId="JOB456",
        state="RUNNING",
        dateCreated="2026-11-17 10:00",
        dateStarted="2026-11-17 10:01",
        dateFinished=None,
    )
    sdk.get_job.return_value = job
    result = runner.invoke(cli.app, ["jobs", "status", "STUDY", "BATCH123"])
    assert result.exit_code == 0
    sdk.get_job.assert_called_once_with("STUDY", "BATCH123")
    assert "Found 1 jobs:" in result.stdout
    assert "Batch ID" in result.stdout
    assert "Job ID" in result.stdout
    assert "State" in result.stdout
    assert "Date Created" in result.stdout
    assert "Date Started" in result.stdout
    assert "Date Finished" in result.stdout
    assert "Progress" not in result.stdout
    assert "BATCH123" in result.stdout
    assert "JOB456" in result.stdout
    assert "RUNNING" in result.stdout
    assert "2026-11-17 10:00" in result.stdout
    assert "2026-11-17 10:01" in result.stdout
    assert "-" in result.stdout
    # ANSI escape sequences stripped on non-tty
    assert "\x1b[" not in result.stdout


def test_jobs_wait_success(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that jobs wait outputs formatted table headers and six upstream fields."""
    job = JobStatus(
        batchId="BATCH123",
        jobId="JOB456",
        state="COMPLETE",
        dateCreated="2026-11-17 10:00",
        dateStarted="2026-11-17 10:01",
        dateFinished="2026-11-17 10:05",
    )
    sdk.poll_job.return_value = job
    result = runner.invoke(cli.app, ["jobs", "wait", "STUDY", "BATCH123"])
    assert result.exit_code == 0
    sdk.poll_job.assert_called_once_with(
        "STUDY", "BATCH123", interval=5, timeout=300, on_progress=ANY
    )
    assert "Found 1 jobs:" in result.stdout
    assert "Batch ID" in result.stdout
    assert "Job ID" in result.stdout
    assert "State" in result.stdout
    assert "Date Created" in result.stdout
    assert "Date Started" in result.stdout
    assert "Date Finished" in result.stdout
    assert "Progress" not in result.stdout
    assert "BATCH123" in result.stdout
    assert "COMPLETE" in result.stdout
    assert "2026-11-17 10:01" in result.stdout
    assert "\x1b[" not in result.stdout


def test_jobs_missing_timestamps_hyphens(runner: CliRunner, sdk: MagicMock) -> None:
    """Handle terminal jobs with missing timestamp fields by printing hyphens in table cells."""
    job = JobStatus(
        batchId="BATCH-TERM",
        jobId="JOB-TERM",
        state="CANCELLED",
        progress=10,
        dateCreated="",
        dateFinished=None,
    )
    sdk.get_job.return_value = job
    result = runner.invoke(cli.app, ["jobs", "status", "STUDY", "BATCH-TERM"])
    assert result.exit_code == 0
    # Both date_created ("") and date_finished (None) should render as "-"
    assert "BATCH-TERM" in result.stdout
    assert "CANCELLED" in result.stdout
    row_line = [line for line in result.stdout.splitlines() if "BATCH-TERM" in line][0]
    cells = [c.strip() for c in row_line.split("|")]
    # Cells: Batch Id, Job Id, State, Progress, Date Created, Date Finished
    assert cells[4] == "-"
    assert cells[5] == "-"


def test_jobs_status_json_format(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that jobs status supports --format json preserving envelope structure."""
    job = JobStatus(batchId="BATCH_J", jobId="JOB_J", state="RUNNING", progress=50)
    sdk.get_job.return_value = job
    result = runner.invoke(cli.app, ["jobs", "status", "STUDY", "BATCH_J", "--format", "json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["schemaVersion"] == "1.0"
    assert payload["resource"] == "jobs"
    assert payload["status"] == "complete"
    assert payload["count"] == 1
    assert payload["items"][0]["batchId"] == "BATCH_J"
    assert payload["items"][0]["state"] == "RUNNING"


def test_jobs_wait_json_format(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that jobs wait supports --format json preserving envelope structure."""
    job = JobStatus(batchId="BATCH_W", jobId="JOB_W", state="COMPLETE", progress=100)
    sdk.poll_job.return_value = job
    result = runner.invoke(cli.app, ["jobs", "wait", "STUDY", "BATCH_W", "--format", "json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["schemaVersion"] == "1.0"
    assert payload["resource"] == "jobs"
    assert payload["status"] == "complete"
    assert payload["count"] == 1
    assert payload["items"][0]["batchId"] == "BATCH_W"
    assert payload["items"][0]["state"] == "COMPLETE"


@pytest.mark.parametrize(
    ("state", "expected_code"),
    [
        ("RUNNING", "\x1b[33mRUNNING\x1b[0m"),
        ("QUEUED", "\x1b[33mQUEUED\x1b[0m"),
        ("COMPLETE", "\x1b[32mCOMPLETE\x1b[0m"),
        ("COMPLETED", "\x1b[32mCOMPLETED\x1b[0m"),
        ("FAILED", "\x1b[31mFAILED\x1b[0m"),
        ("CANCELLED", "\x1b[31mCANCELLED\x1b[0m"),
        ("TIMEOUT", "\x1b[31mTIMEOUT\x1b[0m"),
    ],
)
def test_jobs_status_colors_on_tty(
    runner: CliRunner,
    sdk: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    expected_code: str,
) -> None:
    """Test that job states display correct ANSI colors when stdout is interactive (TTY)."""
    job = JobStatus(batchId="BATCH_C", jobId="JOB_C", state=state, progress=50)
    sdk.get_job.return_value = job
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("IMEDNET_HIGH_CONTRAST", raising=False)
    result = runner.invoke(cli.app, ["jobs", "status", "STUDY", "BATCH_C"], tty=True)
    assert result.exit_code == 0
    assert expected_code in result.stdout


@pytest.mark.parametrize(
    ("state", "expected_code"),
    [
        ("COMPLETE", "\x1b[1;38;2;0;255;102;48;2;0;0;0mCOMPLETE\x1b[0m"),
        ("RUNNING", "\x1b[1;38;2;255;255;0;48;2;0;0;0mRUNNING\x1b[0m"),
        ("CANCELLED", "\x1b[1;38;2;255;153;255;48;2;0;0;0mCANCELLED\x1b[0m"),
        ("TIMEOUT", "\x1b[1;38;2;255;153;255;48;2;0;0;0mTIMEOUT\x1b[0m"),
    ],
)
def test_jobs_status_colors_high_contrast(
    runner: CliRunner,
    sdk: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    expected_code: str,
) -> None:
    """Test that job states honor >= 7:1 high contrast badge mapping on TTY."""
    job = JobStatus(batchId="BATCH_HC", jobId="JOB_HC", state=state, progress=50)
    sdk.get_job.return_value = job
    monkeypatch.setenv("IMEDNET_HIGH_CONTRAST", "1")
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    result = runner.invoke(cli.app, ["jobs", "status", "STUDY", "BATCH_HC"], tty=True)
    assert result.exit_code == 0
    assert expected_code in result.stdout


def test_intervals_list_success(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that intervals list success."""
    obj = MagicMock()
    obj.interval_id = 1
    obj.interval_name = "Baseline"
    obj.interval_sequence = 10
    sdk.intervals.list.return_value = [obj]
    result = runner.invoke(cli.app, ["intervals", "list", "STUDY"])
    assert result.exit_code == 0
    sdk.intervals.list.assert_called_once_with("STUDY")
    assert "Found 1 intervals:" in result.stdout
    assert "Baseline" in result.stdout


def test_intervals_list_empty(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that intervals list empty."""
    sdk.intervals.list.return_value = []
    result = runner.invoke(cli.app, ["intervals", "list", "STUDY"])
    assert result.exit_code == 0
    assert "No intervals found." in result.stdout


def test_visits_list_success(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that visits list success."""
    obj = MagicMock()
    obj.visit_id = 100
    obj.interval_name = "Baseline"
    obj.subject_key = "SUB-001"
    obj.visit_date = "2023-01-15"
    sdk.visits.list.return_value = [obj]
    result = runner.invoke(cli.app, ["visits", "list", "STUDY"])
    assert result.exit_code == 0
    sdk.visits.list.assert_called_once_with("STUDY")
    assert "Found 1 visits:" in result.stdout
    assert "Baseline" in result.stdout
    assert "SUB-001" in result.stdout


def test_visits_list_empty(runner: CliRunner, sdk: MagicMock) -> None:
    """Test that visits list empty."""
    sdk.visits.list.return_value = []
    result = runner.invoke(cli.app, ["visits", "list", "STUDY"])
    assert result.exit_code == 0
    assert "No visits found." in result.stdout


def test_workflows_stub_uninstalled_mocked(monkeypatch, capsys):
    monkeypatch.setattr("importlib.metadata.entry_points", lambda **kwargs: [])
    from imednet.cli import get_parser

    parser = get_parser()

    # We can parse args
    args = parser.parse_args(["workflows"])

    import pytest

    with pytest.raises(SystemExit) as e:
        args.func(args)
    assert e.value.code == 1
    _out, err = capsys.readouterr()
    assert "The workflows plugin is not installed." in err
    assert "how-to/install.html" in err
    # These installs fail or downgrade imednet while the companion packages are not on PyPI
    assert "pip install" not in err


def test_cli_subcommand_typo_suggestion(runner: CliRunner) -> None:
    """Mistyped top-level and nested subcommands exit 2 with a Did you mean suggestion."""
    typo_cmd = "stude" + "is"
    result = runner.invoke(cli.app, [typo_cmd])
    assert result.exit_code == 2
    assert "Did you mean 'studies'?" in result.stderr

    nested = runner.invoke(cli.app, ["studies", "lst"])
    assert nested.exit_code == 2
    assert "Did you mean 'list'?" in nested.stderr

    no_match = runner.invoke(cli.app, ["zzzzzzzzzz"])
    assert no_match.exit_code == 2
    assert "Did you mean" not in no_match.stderr


def test_format_config_error_consumes_structured_hint_and_redacts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_format_config_error uses ConfigurationError.hint, appends --simulation, and redacts secrets."""
    from imednet.cli.utils.context import _format_config_error
    from imednet.errors import ConfigurationError
    from imednet.errors.hints import resolve_config_recovery_hint

    secret = "secret-config-val-999"  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_API_KEY", secret)
    err = ConfigurationError(
        f"Invalid credential {secret}",
        hint=resolve_config_recovery_hint("both"),
    )
    rendered = _format_config_error(err)
    assert "IMEDNET_API_KEY" in rendered
    assert "IMEDNET_SECURITY_KEY" in rendered
    assert "IMEDNET_OIDC_TOKEN" in rendered
    assert "--simulation" in rendered
    assert secret not in rendered

    plain = _format_config_error(ValueError("plain value error"))
    assert "plain value error" in plain
    assert "--simulation" in plain


def test_plugin_load_exception(monkeypatch, capsys):
    class BrokenEntryPoint:
        name = "broken"

        def load(self):
            raise ValueError("Test error loading plugin")

    monkeypatch.setattr("importlib.metadata.entry_points", lambda **kwargs: [BrokenEntryPoint()])
    from imednet.cli import get_parser

    get_parser()

    _out, err = capsys.readouterr()
    assert "Warning: Failed to load CLI plugin 'broken': Test error loading plugin" in err


def test_cli_subcommand_isolation(runner: CliRunner) -> None:
    """Verify that internal development scripts are not registered as CLI subcommands."""
    import argparse

    from imednet.cli import get_parser

    parser = get_parser()
    subparser_actions = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    assert len(subparser_actions) == 1
    registered_subcommands = set(subparser_actions[0].choices.keys())

    # Core clinical commands should be registered
    expected_core_commands = {
        "studies",
        "records",
        "export",
        "datadict",
        "sites",
        "subjects",
        "queries",
        "variables",
        "record-revisions",
        "intervals",
        "jobs",
        "visits",
        "users",
        "codings",
    }
    assert expected_core_commands.issubset(registered_subcommands)

    # Repository maintenance script names should not be registered as subcommands
    internal_script_commands = [
        "aggregate-verification",
        "build-docs",
        "check-root-files",
        "ci-plan",
        "post-smoke-record",
        "tighten-dependencies",
        "typecheck-docs",
        "validate-diagrams",
        "validate-docs",
        "validate-package-consumption",
    ]
    for script_cmd in internal_script_commands:
        assert script_cmd not in registered_subcommands

    # Dynamic check against all python scripts in root scripts/ directory if present
    repo_root = Path(__file__).resolve().parents[3]
    scripts_dir = repo_root / "scripts"
    if scripts_dir.is_dir():
        for script_file in scripts_dir.glob("*.py"):
            if script_file.name == "__init__.py":
                continue
            script_cmd = script_file.stem.replace("_", "-")
            assert script_cmd not in registered_subcommands

    # Invoking an obsolete script command should fail with an invalid choice error
    result = runner.invoke(cli.app, ["ci-plan"])
    assert result.exit_code != 0
    assert "invalid choice" in result.stderr or "unrecognized" in result.stderr


def test_root_help_without_arguments(runner: CliRunner) -> None:
    """Invoking imednet without arguments displays the main root help banner."""
    result = runner.invoke(cli.app, [])
    assert result.exit_code == 0
    assert "iMednet SDK Command Line Interface" in result.stdout
    assert "options:" in result.stdout or "optional arguments:" in result.stdout


@pytest.mark.parametrize(
    "cmd",
    [
        "datadict",
        "studies",
        "queries",
        "variables",
        "record-revisions",
        "sites",
        "export",
        "subjects",
        "intervals",
        "jobs",
        "records",
        "visits",
        "users",
        "codings",
    ],
)
def test_noun_commands_show_contextual_help(runner: CliRunner, cmd: str) -> None:
    """Invoking any of the core noun commands without sub-actions displays contextual help."""
    result = runner.invoke(cli.app, [cmd])
    assert result.exit_code == 0
    assert "usage:" in result.stdout
    assert f" {cmd} " in result.stdout
    if cmd != "datadict":
        assert "iMednet SDK Command Line Interface" not in result.stdout


def test_high_contrast_with_subcommand(runner: CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    """Invoking imednet --high-contrast records activates high contrast during run and cleans up afterward."""
    monkeypatch.delenv("IMEDNET_HIGH_CONTRAST", raising=False)
    observed_during_run: list[str | None] = []
    orig_find = cli._find_active_subparser

    def _spy_find(parser: Any, raw_args: list[str]) -> Any:
        observed_during_run.append(os.environ.get("IMEDNET_HIGH_CONTRAST"))
        return orig_find(parser, raw_args)

    monkeypatch.setattr(cli, "_find_active_subparser", _spy_find)
    result = runner.invoke(cli.app, ["--high-contrast", "records"])
    assert result.exit_code == 0
    assert "usage:" in result.stdout
    assert " records " in result.stdout
    assert "iMednet SDK Command Line Interface" not in result.stdout
    assert observed_during_run == ["1"]
    assert "IMEDNET_HIGH_CONTRAST" not in os.environ


def test_plugin_subparser_help(runner: CliRunner) -> None:
    """Invoking a plugin command such as workflows displays its contextual help."""
    result = runner.invoke(cli.app, ["workflows"])
    assert result.exit_code == 0
    assert "usage:" in result.stdout
    assert " workflows " in result.stdout
    assert "extract-records" in result.stdout
    assert "sync-worker" in result.stdout
    assert "state" in result.stdout
    assert "iMednet SDK Command Line Interface" not in result.stdout


def test_nested_plugin_subparser_help(runner: CliRunner) -> None:
    """Invoking nested subparser workflows state displays state subparser help."""
    result = runner.invoke(cli.app, ["workflows", "state"])
    assert result.exit_code == 0
    assert "usage:" in result.stdout
    assert " workflows state " in result.stdout
    assert "show" in result.stdout
    assert "set" in result.stdout
    assert "reset" in result.stdout
    assert "iMednet SDK Command Line Interface" not in result.stdout


def test_module_reload_without_dotenv_emits_no_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reloading imednet.cli when python-dotenv is not installed produces no stderr noise."""
    monkeypatch.setitem(sys.modules, "dotenv", None)
    capsys.readouterr()  # Flush any previous buffers
    importlib.reload(cli)
    captured = capsys.readouterr()
    assert captured.err == ""


def test_cli_help_without_dotenv_emits_no_stderr(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Displaying root CLI help when python-dotenv is not installed produces no stderr noise."""
    monkeypatch.setitem(sys.modules, "dotenv", None)
    result = runner.invoke(cli.app, ["--help"])
    assert result.exit_code == 0
    assert result.stderr == ""
    assert "iMednet SDK Command Line Interface" in result.stdout


def test_cli_subparser_help_without_dotenv_emits_no_stderr(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Displaying subcommand help when python-dotenv is not installed produces no stderr noise."""
    monkeypatch.setitem(sys.modules, "dotenv", None)
    result = runner.invoke(cli.app, ["studies", "--help"])
    assert result.exit_code == 0
    assert result.stderr == ""


def test_cli_command_with_env_credentials_without_dotenv_emits_no_stderr(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Running an SDK command when credentials exist in env and dotenv is absent produces no stderr noise."""
    monkeypatch.setitem(sys.modules, "dotenv", None)
    sdk.studies.list.return_value = []
    result = runner.invoke(cli.app, ["studies", "list"])
    assert result.exit_code == 0
    assert result.stderr == ""


def test_get_sdk_without_dotenv_reports_missing_credentials(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing credentials when dotenv is not installed prints standard error without dotenv warning."""
    monkeypatch.setitem(sys.modules, "dotenv", None)
    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_OIDC_TOKEN", raising=False)
    result = runner.invoke(cli.app, ["studies", "list"])
    assert result.exit_code == 1
    assert "Warning: python-dotenv not installed" not in result.stderr
    assert (
        "Error: IMEDNET_API_KEY and IMEDNET_SECURITY_KEY environment variables must be set."
        in result.stderr
    )
    assert result.stdout == ""


def test_get_sdk_with_env_file_but_no_python_dotenv(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When a user provides a .env file without python-dotenv, the CLI loads it via stdlib fallback."""
    monkeypatch.setitem(sys.modules, "dotenv", None)
    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_OIDC_TOKEN", raising=False)
    monkeypatch.setenv("IMEDNET_CONFIG_FILE", str(tmp_path / "missing-config.toml"))

    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "IMEDNET_API_KEY=file_key",
                "IMEDNET_SECURITY_KEY=file_secret",
                "IMEDNET_SIMULATION_MODE=true",
                "",
            ]
        )
    )
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(cli.app, ["studies", "list", "--format", "json"])
    assert result.exit_code == 0, result.stderr
    assert "Warning: python-dotenv not installed" not in result.stderr
    assert "IMEDNET_API_KEY" not in os.environ
    assert "IMEDNET_SECURITY_KEY" not in os.environ
    assert "IMEDNET_SIMULATION_MODE" not in os.environ


def test_get_sdk_does_not_reload_dotenv_directly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """get_sdk relies on app() preloading .env once and never calls untracked load_dotenv()."""
    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_OIDC_TOKEN", raising=False)
    monkeypatch.setenv("IMEDNET_CONFIG_FILE", str(tmp_path / "missing-config.toml"))

    fake_dotenv = ModuleType("dotenv")
    called = False

    def fake_load_dotenv() -> None:
        nonlocal called
        called = True

    fake_dotenv.load_dotenv = fake_load_dotenv  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "dotenv", fake_dotenv)

    from imednet.cli.utils.context import get_sdk

    with pytest.raises(SystemExit) as exc_info:
        get_sdk()
    assert exc_info.value.code == 1
    assert called is False


def test_get_sdk_skips_dotenv_when_credentials_present(monkeypatch: pytest.MonkeyPatch) -> None:
    """get_sdk does not attempt to load dotenv when credentials already exist in environment."""
    monkeypatch.setenv("IMEDNET_API_KEY", "env_key")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "env_secret")

    fake_dotenv = ModuleType("dotenv")
    called = False

    def fake_load_dotenv() -> None:
        nonlocal called
        called = True

    fake_dotenv.load_dotenv = fake_load_dotenv  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "dotenv", fake_dotenv)

    from imednet.cli.utils.context import get_sdk

    sdk_instance = get_sdk()
    try:
        assert called is False
        assert sdk_instance.config.api_key == "env_key"  # pragma: allowlist secret
        assert sdk_instance.config.security_key == "env_secret"
    finally:
        sdk_instance.close()


def test_get_sdk_handles_dotenv_parse_error_gracefully(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """get_sdk ignores dotenv parse or loading errors gracefully and reports missing credentials."""
    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_OIDC_TOKEN", raising=False)

    fake_dotenv = ModuleType("dotenv")

    def broken_load() -> None:
        raise ValueError("Malformed .env file syntax error")

    fake_dotenv.load_dotenv = broken_load  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "dotenv", fake_dotenv)

    result = runner.invoke(cli.app, ["studies", "list"])
    assert result.exit_code == 1
    assert "Malformed .env file syntax error" not in result.stderr
    assert (
        "Error: IMEDNET_API_KEY and IMEDNET_SECURITY_KEY environment variables must be set."
        in result.stderr
    )


def test_cli_parses_args_before_reading_dotenv_and_keeps_os_environ_clean(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """app() parses CLI flags before reading .env and never injects .env secrets into os.environ."""
    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_OIDC_TOKEN", raising=False)
    monkeypatch.delenv("IMEDNET_SIMULATION_MODE", raising=False)
    monkeypatch.setenv("IMEDNET_CONFIG_FILE", str(tmp_path / "missing-config.toml"))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "none")

    (tmp_path / ".env").write_text(
        "\n".join(
            [
                "IMEDNET_API_KEY=dotenv_only_key",
                "IMEDNET_SECURITY_KEY=dotenv_only_sec",
                "IMEDNET_SIMULATION_MODE=true",
                "",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    # --help exits during parse_args without reading .env
    read_calls = 0
    original_read = cli._read_dotenv_values

    def _counting_read() -> dict[str, str]:
        nonlocal read_calls
        read_calls += 1
        return original_read()

    monkeypatch.setattr(cli, "_read_dotenv_values", _counting_read)
    help_result = runner.invoke(cli.app, ["--help"])
    assert help_result.exit_code == 0
    assert read_calls == 0

    # During command execution, credentials are read from scoped context, not os.environ
    env_snapshot: dict[str, str | None] = {}
    original_get_sdk = cli.utils.context.get_sdk

    def _inspecting_get_sdk() -> Any:
        env_snapshot["api_key"] = os.environ.get("IMEDNET_API_KEY")
        env_snapshot["security_key"] = os.environ.get("IMEDNET_SECURITY_KEY")
        env_snapshot["simulation_mode"] = os.environ.get("IMEDNET_SIMULATION_MODE")
        return original_get_sdk()

    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", _inspecting_get_sdk)
    cmd_result = runner.invoke(cli.app, ["studies", "list", "--format", "json"])
    assert cmd_result.exit_code == 0, cmd_result.stderr
    assert read_calls == 1
    assert env_snapshot == {
        "api_key": None,
        "security_key": None,
        "simulation_mode": None,
    }
    assert "IMEDNET_API_KEY" not in os.environ
    assert "IMEDNET_SECURITY_KEY" not in os.environ
    assert "IMEDNET_SIMULATION_MODE" not in os.environ


def test_get_sdk_forwards_resolved_config_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """get_sdk resolves load_config once and preserves oidc_token, timeout, strict_mode, and simulation_mode."""
    from unittest.mock import patch

    import imednet.config as config_mod
    from imednet.auth.oidc import OIDCAuth
    from imednet.cli.utils.context import get_sdk

    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
    monkeypatch.setenv("IMEDNET_OIDC_TOKEN", "cli-oidc-token")
    monkeypatch.setenv("IMEDNET_BASE_URL", "https://cli.imednet.example")
    monkeypatch.setenv("IMEDNET_TIMEOUT", "52.5")
    monkeypatch.setenv("IMEDNET_STRICT_MODE", "true")

    call_count = 0
    real_load = config_mod.load_config

    def spy_load(*args: object, **kwargs: object) -> config_mod.Config:
        nonlocal call_count
        call_count += 1
        return real_load(*args, **kwargs)  # type: ignore[arg-type]

    with (
        patch("imednet.cli.utils.context.load_config", side_effect=spy_load),
        patch("imednet.sdk.load_config", side_effect=spy_load),
        patch("imednet.core.base_client.load_config", side_effect=spy_load),
    ):
        sdk_instance = get_sdk()
        try:
            assert call_count == 1
            assert isinstance(sdk_instance.auth, OIDCAuth)
            assert sdk_instance.config.oidc_token == "cli-oidc-token"
            assert sdk_instance.config.base_url == "https://cli.imednet.example"
            assert sdk_instance.config.timeout == 52.5
            assert sdk_instance.config.strict_mode is True
        finally:
            sdk_instance.close()

    monkeypatch.delenv("IMEDNET_OIDC_TOKEN", raising=False)
    monkeypatch.setenv("IMEDNET_SIMULATION_MODE", "true")
    sim_sdk = get_sdk()
    try:
        assert sim_sdk.config.simulation_mode is True
    finally:
        sim_sdk.close()


def test_jobs_wait_failed_terminal_state_exit(runner: CliRunner, sdk: MagicMock) -> None:
    """When a job ends in FAILED state under default policy, jobs wait exits 1 with resolved table stdout and diagnostic stderr."""
    from imednet.utils.job_poller import JobFailedError

    job = JobStatus(
        batchId="BATCH-FAIL",
        jobId="JOB-FAIL",
        state="FAILED",
        progress=80,
        results={"error": "Database constraint violation", "failed": 1},
    )
    sdk.poll_job.side_effect = JobFailedError("Job BATCH-FAIL ended in state FAILED", job)

    result = runner.invoke(cli.app, ["jobs", "wait", "STUDY", "BATCH-FAIL"])
    assert result.exit_code == 1
    assert "BATCH-FAIL" in result.stdout
    assert "Total Records" in result.stdout
    assert "Failed Records" in result.stdout
    assert "Job Error: Job BATCH-FAIL ended in state FAILED" in result.stderr
    assert "Unexpected error:" not in result.stderr


def test_jobs_wait_cancelled_terminal_state_exit(runner: CliRunner, sdk: MagicMock) -> None:
    """When a job ends in CANCELLED state under default policy, jobs wait exits 1 with resolved table stdout and diagnostic stderr."""
    from imednet.utils.job_poller import JobFailedError

    job = JobStatus(
        batchId="BATCH-CANCEL",
        jobId="JOB-CANCEL",
        state="CANCELLED",
        progress=30,
    )
    sdk.poll_job.side_effect = JobFailedError("Job BATCH-CANCEL ended in state CANCELLED", job)

    result = runner.invoke(cli.app, ["jobs", "wait", "STUDY", "BATCH-CANCEL"])
    assert result.exit_code == 1
    assert "BATCH-CANCEL" in result.stdout
    assert "CANCELLED" in result.stdout
    assert "Total Records" in result.stdout
    assert "Job Error: Job BATCH-CANCEL ended in state CANCELLED" in result.stderr
    assert "Unexpected error:" not in result.stderr


def test_jobs_wait_timeout_error_exit(runner: CliRunner, sdk: MagicMock) -> None:
    """When job polling times out, jobs wait exits with code 1, clean stdout in table mode, and diagnostic stderr."""
    from imednet.utils.job_poller import JobTimeoutError

    sdk.poll_job.side_effect = JobTimeoutError("Job BATCH-TIMEOUT timed out after 300 seconds")
    result = runner.invoke(cli.app, ["jobs", "wait", "STUDY", "BATCH-TIMEOUT"])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "Job Error: Job BATCH-TIMEOUT timed out after 300 seconds" in result.stderr
    assert "Unexpected error:" not in result.stderr

    sdk.poll_job.side_effect = TimeoutError("Polling exceeded timeout of 300s")
    result2 = runner.invoke(cli.app, ["jobs", "wait", "STUDY", "BATCH-TIMEOUT2"])
    assert result2.exit_code == 1
    assert result2.stdout == ""
    assert "Job Error: Polling exceeded timeout of 300s" in result2.stderr
    assert "Unexpected error:" not in result2.stderr


def test_jobs_wait_failure_json_mode_atomic_no_stdout(runner: CliRunner, sdk: MagicMock) -> None:
    """In JSON mode, poller failures exit 1 and emit a single valid status='failed' JSON envelope."""
    from imednet.utils.job_poller import JobFailedError

    job = JobStatus(batchId="BATCH-JFAIL", state="FAILED", progress=90)
    sdk.poll_job.side_effect = JobFailedError("Job BATCH-JFAIL ended in state FAILED", job)

    result = runner.invoke(cli.app, ["jobs", "wait", "STUDY", "BATCH-JFAIL", "--format", "json"])
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["schemaVersion"] == "1.0"
    assert payload["resource"] == "jobs"
    assert payload["status"] == "failed"
    assert payload["count"] == 1
    assert payload["items"][0]["batchId"] == "BATCH-JFAIL"
    assert payload["items"][0]["state"] == "FAILED"
    assert "Job BATCH-JFAIL ended in state FAILED" in result.stderr


@pytest.mark.parametrize("command", ["status", "wait"])
@pytest.mark.parametrize("tty", [False, True])
def test_jobs_json_mode_interactive_and_redirected(
    runner: CliRunner,
    sdk: MagicMock,
    command: str,
    tty: bool,
) -> None:
    """JSON output on both interactive and redirected stdout remains a clean single envelope without ANSI or progress."""
    job = JobStatus(
        batchId="BATCH-STREAM",
        jobId="JOB-STREAM",
        state="COMPLETE",
        progress=100,
        dateCreated="2026-11-17T09:00:00Z",
        dateStarted="2026-11-17T09:01:00Z",
        dateFinished="2026-11-17T09:04:00Z",
        resultUrl="https://example.com/api/v1/jobs/BATCH-STREAM/result",
        results={
            "total": 2,
            "success": 2,
            "failed": 0,
            "details": [{"id": 1, "status": "PASS"}, {"id": 2, "status": "PASS"}],
        },
    )
    sdk.get_job.return_value = job
    sdk.poll_job.return_value = job

    result = runner.invoke(
        cli.app, ["jobs", command, "STUDY", "BATCH-STREAM", "--format", "json"], tty=tty
    )
    assert result.exit_code == 0
    # No ANSI escape sequences anywhere in stdout
    assert "\x1b[" not in result.stdout
    # Progress text must never appear on stdout
    assert "Fetching" not in result.stdout
    # Must parse cleanly as exactly one JSON object
    payload = json.loads(result.stdout)
    assert payload["schemaVersion"] == "1.0"
    assert payload["resource"] == "jobs"
    assert payload["status"] == "complete"
    assert payload["count"] == 1
    expected_item = job.model_dump(mode="json", by_alias=True)
    if command == "wait":
        expected_item["totalRecords"] = job.total_records
        expected_item["successfulRecords"] = job.successful_records
        expected_item["failedRecords"] = job.failed_records
    assert payload["items"] == [expected_item]
    assert payload["items"][0] == expected_item
    assert payload["items"][0]["results"] == job.results
    assert payload["items"][0]["resultUrl"] == job.result_url
    assert payload["items"][0]["dateStarted"] == job.date_started


@pytest.mark.parametrize(
    ("argv", "attr", "expected_args", "expected_kwargs"),
    [
        (
            ["studies", "list", "-f", "study_key=S1", "--filter", "study_type=Clinical"],
            "studies",
            (),
            {"study_key": "S1", "study_type": "Clinical"},
        ),
        (
            ["sites", "list", "STUDY", "-f", "site_name=General", "--filter", "site_id=10"],
            "sites",
            ("STUDY",),
            {"site_name": "General", "site_id": 10},
        ),
        (
            ["forms", "list", "STUDY", "-f", "form_key=DM", "--filter", "disabled=false"],
            "forms",
            ("STUDY",),
            {"form_key": "DM", "disabled": False},
        ),
        (
            ["variables", "list", "STUDY", "-f", "variable_name=AGE", "--filter", "disabled=false"],
            "variables",
            ("STUDY",),
            {"variable_name": "AGE", "disabled": False},
        ),
        (
            [
                "visits",
                "list",
                "STUDY",
                "-f",
                "interval_name=Screening",
                "--filter",
                "subject_key=001",
            ],
            "visits",
            ("STUDY",),
            {"interval_name": "Screening", "subject_key": "001"},
        ),
        (
            ["queries", "list", "STUDY", "-f", "subject_key=001", "--filter", "variable=AGE"],
            "queries",
            ("STUDY",),
            {"subject_key": "001", "variable": "AGE"},
        ),
        (
            [
                "record-revisions",
                "list",
                "STUDY",
                "-f",
                "subject_key=001",
                "--filter",
                "record_revision>=2",
            ],
            "record_revisions",
            ("STUDY",),
            {"subject_key": "001", "record_revision": (">=", 2)},
        ),
        (
            ["records", "list", "STUDY", "-f", "form_key=AE", "--filter", "deleted=false"],
            "records",
            ("STUDY",),
            {"form_key": "AE", "deleted": False},
        ),
    ],
)
def test_all_nine_list_commands_repeatable_filter_forwarding(
    runner: CliRunner,
    sdk: MagicMock,
    argv: list[str],
    attr: str,
    expected_args: tuple[str, ...],
    expected_kwargs: dict[str, object],
) -> None:
    """Repeatable -f and --filter options forward parsed kwargs across all nine list commands."""
    getattr(sdk, attr).list.return_value = []
    result = runner.invoke(cli.app, argv)
    assert result.exit_code == 0
    getattr(sdk, attr).list.assert_called_once_with(*expected_args, **expected_kwargs)


@pytest.mark.parametrize(
    ("subcommand", "attr", "expected_args"),
    [
        ("studies", "studies", ()),
        ("sites", "sites", ("STUDY",)),
        ("forms", "forms", ("STUDY",)),
        ("variables", "variables", ("STUDY",)),
        ("intervals", "intervals", ("STUDY",)),
        ("visits", "visits", ("STUDY",)),
        ("queries", "queries", ("STUDY",)),
        ("record-revisions", "record_revisions", ("STUDY",)),
        ("records", "records", ("STUDY",)),
        ("subjects", "subjects", ("STUDY",)),
        ("codings", "codings", ("STUDY",)),
    ],
)
def test_unfiltered_list_commands_pass_no_extra_kwargs(
    runner: CliRunner,
    sdk: MagicMock,
    subcommand: str,
    attr: str,
    expected_args: tuple[str, ...],
) -> None:
    """Unfiltered invocations call sdk.<attr>.list without extra keyword arguments."""
    getattr(sdk, attr).list.return_value = []
    argv = [subcommand, "list", *expected_args]
    result = runner.invoke(cli.app, argv)
    assert result.exit_code == 0
    getattr(sdk, attr).list.assert_called_once_with(*expected_args)


def test_records_list_record_data_filter_and_none_bypass(
    runner: CliRunner,
    sdk: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """records list forwards --record-data-filter, literal none bypass, and CSV export."""
    sdk.records.list.return_value = []
    res = runner.invoke(
        cli.app,
        [
            "records",
            "list",
            "STUDY",
            "-f",
            "form_key=AE",
            "--record-data-filter",
            "AESER==Serious;AGE>=18",
        ],
    )
    assert res.exit_code == 0
    sdk.records.list.assert_called_once_with(
        "STUDY",
        form_key="AE",
        record_data_filter="AESER==Serious;AGE>=18",
    )

    sdk.records.list.reset_mock()
    res_none = runner.invoke(cli.app, ["records", "list", "STUDY", "--record-data-filter", "none"])
    assert res_none.exit_code == 0
    sdk.records.list.assert_called_once_with("STUDY", record_data_filter="none")

    sdk.records.list.reset_mock()
    rec = MagicMock()
    rec.model_dump.return_value = {"recordId": 1}
    sdk.records.list.return_value = [rec]
    monkeypatch.chdir(tmp_path)
    res_csv = runner.invoke(
        cli.app,
        [
            "records",
            "list",
            "STUDY",
            "--record-data-filter",
            'AETERM=~"^Head"',
            "--output",
            "csv",
        ],
    )
    assert res_csv.exit_code == 0
    assert (tmp_path / "records.csv").exists()
    sdk.records.list.assert_called_once_with("STUDY", record_data_filter='AETERM=~"^Head"')


@pytest.mark.parametrize(
    "bad_rdf",
    [
        "",
        "   ",
        "badfilter",
        "AGE >= 18",
        "AESER==Serious;AGE>=18,SEX==F",
        'AETERM=="Unclosed',
    ],
)
def test_records_list_invalid_record_data_filter_exits_before_sdk(
    runner: CliRunner,
    sdk: MagicMock,
    bad_rdf: str,
) -> None:
    """Invalid --record-data-filter syntax exits with code 1 before calling sdk.records.list."""
    result = runner.invoke(
        cli.app,
        ["records", "list", "STUDY", "--record-data-filter", bad_rdf],
    )
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "Invalid record data filter" in result.stderr
    sdk.records.list.assert_not_called()


def test_records_list_output_conflicts_checked_before_filters(
    runner: CliRunner,
    sdk: MagicMock,
) -> None:
    """records list checks --output conflicts and invalid output format before filter validation."""
    conflict = runner.invoke(
        cli.app,
        [
            "records",
            "list",
            "STUDY",
            "--output",
            "json",
            "--format",
            "json",
            "--filter",
            "badfilter",
            "--record-data-filter",
            "badfilter",
        ],
    )
    assert conflict.exit_code == 1
    assert conflict.stdout == ""
    assert "Choose --format json for stdout or --output for a file." in conflict.stderr
    sdk.records.list.assert_not_called()

    bad_fmt = runner.invoke(
        cli.app,
        [
            "records",
            "list",
            "STUDY",
            "--output",
            "xml",
            "--filter",
            "badfilter",
            "--record-data-filter",
            "badfilter",
        ],
    )
    assert bad_fmt.exit_code == 1
    assert bad_fmt.stdout == ""
    assert "Invalid output format. Use 'json' or 'csv'." in bad_fmt.stderr
    sdk.records.list.assert_not_called()


@pytest.mark.parametrize(
    ("subcommand", "attr"),
    [
        ("sites", "sites"),
        ("forms", "forms"),
        ("variables", "variables"),
        ("visits", "visits"),
        ("queries", "queries"),
        ("record-revisions", "record_revisions"),
        ("records", "records"),
        ("subjects", "subjects"),
        ("codings", "codings"),
    ],
)
@pytest.mark.parametrize(
    "study_filter",
    [
        "study_key=STUDY",
        "studyKey=STUDY",
        "study_key==STUDY,study_key==OTHER",
    ],
)
def test_study_scoped_list_commands_reject_study_key_in_filter(
    runner: CliRunner,
    sdk: MagicMock,
    subcommand: str,
    attr: str,
    study_filter: str,
) -> None:
    """Study-scoped list commands reject study_key and studyKey in --filter without TypeError."""
    result = runner.invoke(cli.app, [subcommand, "list", "STUDY", "-f", study_filter])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "'study_key' and 'studyKey' cannot be used in --filter" in result.stderr
    assert "TypeError" not in result.stderr
    getattr(sdk, attr).list.assert_not_called()


def test_intervals_list_omits_filter_flag(runner: CliRunner, sdk: MagicMock) -> None:
    """Intervals list omits --filter/-f per Table 1 in the upstream Common spec."""
    result = runner.invoke(cli.app, ["intervals", "list", "STUDY", "-f", "intervalId==1"])
    assert result.exit_code == 2
    sdk.intervals.list.assert_not_called()


def test_get_model_value_and_cli_utils_export() -> None:
    """get_model_value resolves first non-None dict or attribute value and stays internal to cli.utils."""
    from types import SimpleNamespace

    from imednet.cli import utils as cli_utils
    from imednet.cli.utils.commands import get_model_value
    from imednet.spi import cli as spi_cli

    assert cli_utils.get_model_value is get_model_value
    assert "get_model_value" in cli_utils.__all__
    assert "get_model_value" not in spi_cli.__all__
    assert "register_list_command" not in spi_cli.__all__
    assert not hasattr(spi_cli, "get_model_value")
    assert not hasattr(spi_cli, "register_list_command")

    mapping = {"primary": None, "secondary": "meddra", "zero": 0, "flag": False}
    assert get_model_value(mapping, "missing", "primary", "secondary") == "meddra"
    assert get_model_value(mapping, "zero") == 0
    assert get_model_value(mapping, "flag") is False
    assert get_model_value(mapping, "missing", "primary", default="fallback") == "fallback"

    obj = SimpleNamespace(primary=None, secondary="whodrug")
    assert get_model_value(obj, "missing", "primary", "secondary") == "whodrug"
    assert get_model_value(obj, "missing", "primary", default="none") == "none"


def test_codings_subjects_users_delegate_to_register_list_command() -> None:
    """codings, subjects, and users have no inline list handlers and preserve parser contracts."""
    import argparse
    import ast
    import inspect

    import imednet.cli.codings as codings_mod
    import imednet.cli.subjects as subjects_mod
    import imednet.cli.users as users_mod
    from imednet.cli import get_parser

    forbidden = {
        "_get_val",
        "list_codings",
        "list_subjects",
        "list_users",
        "_dispatch_list_codings",
        "_dispatch_list_subjects",
        "_dispatch_list_users",
    }
    for mod in (codings_mod, subjects_mod, users_mod):
        tree = ast.parse(inspect.getsource(mod))
        defined_funcs = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        assert forbidden.isdisjoint(defined_funcs), (
            f"{mod.__name__} still defines {forbidden & defined_funcs}"
        )

    parser = get_parser()
    root_sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))

    subjects_parser = root_sub.choices["subjects"]
    subjects_sub = next(
        a for a in subjects_parser._actions if isinstance(a, argparse._SubParsersAction)
    )
    assert set(subjects_sub.choices) == {"list", "register"}

    ns_codings = parser.parse_args(["codings", "list", "STUDY", "-f", "dictionaryName=MedDRA"])
    assert ns_codings.coding_filter == ["dictionaryName=MedDRA"]

    ns_subjects = parser.parse_args(["subjects", "list", "STUDY", "-f", "subject_status=Screened"])
    assert ns_subjects.subject_filter == ["subject_status=Screened"]

    for group_name, expected_help in (
        ("codings", "List codings for a specific study."),
        ("subjects", "List subjects for a specific study."),
        ("users", "List users for a specific study."),
    ):
        group_parser = root_sub.choices[group_name]
        group_sub = next(
            a for a in group_parser._actions if isinstance(a, argparse._SubParsersAction)
        )
        help_map = {act.dest: act.help for act in group_sub._choices_actions}
        assert help_map["list"] == expected_help


def test_preflight_query_order_across_codings_subjects_and_users(
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """codings and subjects validate queries before get_sdk, while users initializes get_sdk first."""
    from imednet import cli

    for preflight_subcmd in ("codings", "subjects"):
        not_called = MagicMock(side_effect=AssertionError("get_sdk called during preflight"))
        monkeypatch.setattr("imednet.cli.utils.context.get_sdk", not_called)
        res = runner.invoke(cli.app, [preflight_subcmd, "list", "STUDY", "--limit", "0"])
        assert res.exit_code == 1
        assert "--limit must be a positive integer" in res.stderr
        not_called.assert_not_called()

    events: list[str] = []
    mock_sdk = MagicMock()
    mock_sdk.close.side_effect = lambda: events.append("sdk_close")

    def _recording_get_sdk() -> MagicMock:
        events.append("get_sdk")
        return mock_sdk

    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", _recording_get_sdk)
    users_res = runner.invoke(cli.app, ["users", "list", "STUDY", "--limit", "0"])
    assert users_res.exit_code == 1
    assert "--limit must be a positive integer" in users_res.stderr
    assert events == ["get_sdk", "sdk_close"]
    mock_sdk.users.list.assert_not_called()


def test_register_list_command_hooks_no_study_and_subparser_reuse(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """register_list_command reuses existing subparsers and supports custom hooks without study_key."""
    import argparse

    from imednet.cli.utils.commands import register_list_command
    from imednet.models.studies import Study

    parser = argparse.ArgumentParser(prog="custom")
    existing_sub = parser.add_subparsers(dest="command")
    other_parser = existing_sub.add_parser("ping", help="Ping command.")
    other_parser.set_defaults(func=lambda _args: None)

    register_list_command(
        parser,
        "studies",
        "studies",
        requires_study_key=False,
        list_help="Custom studies list help.",
        empty_msg="No custom studies.",
        row_mapper=lambda s: {"key": s.study_key, "upper_name": (s.study_name or "").upper()},
        include_filter=False,
        extra_args_fn=lambda p: p.add_argument("--archived", action="store_true", default=False),
        extra_kwargs_fn=lambda a: {"archived": a.archived},
        preflight_query=False,
    )

    sub_actions = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    assert sub_actions == [existing_sub]
    assert set(existing_sub.choices) == {"ping", "list"}

    study = Study(studyKey="ST-1", studyName="Alpha")
    mock_sdk = MagicMock()
    mock_sdk.studies.list.return_value = [study]
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda: mock_sdk)
    monkeypatch.setattr("imednet.cli.utils.grid.is_interactive_terminal", lambda: False)

    # Table mode maps rows via row_mapper and emits human progress on stderr
    ns_table = parser.parse_args(["list", "--archived"])
    ns_table.func(ns_table)
    out_table, err_table = capsys.readouterr()
    assert "Fetching studies..." in err_table
    assert "ALPHA" in out_table
    mock_sdk.studies.list.assert_called_once_with(archived=True)

    # IMEDNET_CLI_OUTPUT_FORMAT=json bypasses row_mapper and emits raw alias-serialized model
    mock_sdk.studies.list.reset_mock()
    monkeypatch.setenv("IMEDNET_CLI_OUTPUT_FORMAT", "json")
    ns_json = parser.parse_args(["list"])
    ns_json.func(ns_json)
    out_json, err_json = capsys.readouterr()
    assert err_json == ""
    payload = json.loads(out_json)
    assert payload["items"] == [study.model_dump(mode="json", by_alias=True)]
    mock_sdk.studies.list.assert_called_once_with(archived=False)


def test_jobs_wait_resolve_results_json_and_table_modes_on_failure_and_timeout(
    runner: CliRunner,
    sdk: MagicMock,
) -> None:
    """AC 3: jobs wait --resolve-results emits status='failed' JSON or extended summary without Unexpected error."""
    from imednet.utils.job_poller import JobFailedError, JobTimeoutError

    failed_job = JobStatus(
        batchId="BATCH-RES-FAIL",
        jobId="JOB-RES-FAIL",
        state="COMPLETED",
        progress=100,
        totalRecords=2,
        successfulRecords=0,
        failedRecords=2,
        results=[
            {
                "subjectKey": "SUBJ-01",
                "formKey": "F_DM",
                "status": "REJECTED",
                "error": "Invalid DOB for ssn=123-45-6789 api_key=sk-cli-secret",  # pragma: allowlist secret
            },
            {
                "subjectKey": "SUBJ-02",
                "formKey": "F_VS",
                "status": "COMPLETED",
                "variableErrors": [
                    {"variable": "V_HR", "message": "Out of bounds email=pat@example.com"}
                ],
            },
        ],
    )
    sdk.poll_job.side_effect = JobFailedError(
        "Job BATCH-RES-FAIL failed with 2 rejected record(s)",
        failed_job,
    )

    # 1. --resolve-results --format json on JobFailedError emits status="failed" JSON and exits 1
    res_json = runner.invoke(
        cli.app,
        ["jobs", "wait", "STUDY", "BATCH-RES-FAIL", "--resolve-results", "--format", "json"],
    )
    assert res_json.exit_code == 1
    assert "Unexpected error:" not in res_json.stderr
    assert "Job Error:" in res_json.stderr
    parsed_fail = json.loads(res_json.stdout)
    assert parsed_fail["status"] == "failed"
    assert parsed_fail["items"][0]["batchId"] == "BATCH-RES-FAIL"
    assert parsed_fail["items"][0]["failedRecords"] == 2
    for leaked in ("123-45-6789", "sk-cli-secret", "pat@example.com"):
        assert leaked not in res_json.stdout
        assert leaked not in res_json.stderr

    # 2. --resolve-results --format json on JobTimeoutError emits status="failed" JSON and exits 1
    sdk.poll_job.side_effect = JobTimeoutError(
        "Job BATCH-RES-TO timed out after 10s token=tok-to-secret"  # pragma: allowlist secret
    )
    res_to_json = runner.invoke(
        cli.app,
        ["jobs", "wait", "STUDY", "BATCH-RES-TO", "--resolve-results", "--format", "json"],
    )
    assert res_to_json.exit_code == 1
    assert "Unexpected error:" not in res_to_json.stderr
    assert "Job Error:" in res_to_json.stderr
    assert "tok-to-secret" not in res_to_json.stdout
    assert "tok-to-secret" not in res_to_json.stderr
    parsed_to = json.loads(res_to_json.stdout)
    assert parsed_to["status"] == "failed"
    assert parsed_to["items"][0]["batchId"] == "BATCH-RES-TO"
    assert parsed_to["items"][0]["state"] == "TIMEOUT"

    # 3. --resolve-results in table mode renders extended summary fields and sanitized record errors
    sdk.poll_job.side_effect = JobFailedError(
        "Job BATCH-RES-FAIL failed with 2 rejected record(s)",
        failed_job,
    )
    res_table = runner.invoke(
        cli.app,
        ["jobs", "wait", "STUDY", "BATCH-RES-FAIL", "--resolve-results"],
    )
    assert res_table.exit_code == 1
    assert "Unexpected error:" not in res_table.stderr
    assert "SUBJ-01" in res_table.stderr
    assert "V_HR" in res_table.stderr
    for leaked in ("123-45-6789", "sk-cli-secret", "pat@example.com"):
        assert leaked not in res_table.stderr
        assert leaked not in res_table.stdout


def test_jobs_status_and_wait_mask_phi_by_default_and_honor_no_mask_phi(
    runner: CliRunner,
    sdk: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """jobs status and jobs wait scrub PHI regardless of --resolve-results, honor --no-mask-phi, and always redact secrets."""
    from imednet.models.study_config import StudyConfiguration

    study_cfg = StudyConfiguration(study_key="STUDY-JOB-PHI", phi_fields=["SITE_MRN"])
    monkeypatch.setattr(
        "imednet.cli.utils.export.resolve_study_configuration",
        lambda sk: study_cfg if sk == "STUDY-JOB-PHI" else None,
    )

    job = JobStatus(
        batchId="B-PHI-1",
        jobId="J-PHI-1",
        state="COMPLETED",
        results=[
            {
                "subjectKey": "SUBJ-01",
                "email": "jane.doe@example.com",
                "SITE_MRN": "MRN-884422",
                "api_key": "sk-job-secret-token",  # pragma: allowlist secret
            }
        ],
        resultError=(
            "Warn email=jane.doe@example.com SITE_MRN=MRN-884422 "
            "token=tok-job-secret-val"  # pragma: allowlist secret
        ),
    )
    sdk.get_job.return_value = job
    sdk.poll_job.return_value = job

    # 1. jobs status --format json masks PHI + secrets by default
    res_status_masked = runner.invoke(
        cli.app, ["jobs", "status", "STUDY-JOB-PHI", "B-PHI-1", "--format", "json"]
    )
    assert res_status_masked.exit_code == 0, res_status_masked.output
    assert "jane.doe@example.com" not in res_status_masked.stdout
    assert "MRN-884422" not in res_status_masked.stdout
    assert "sk-job-secret-token" not in res_status_masked.stdout  # pragma: allowlist secret
    assert "tok-job-secret-val" not in res_status_masked.stdout  # pragma: allowlist secret
    assert "***MASKED***" in res_status_masked.stdout
    assert "SUBJ-01" in res_status_masked.stdout

    # 2. jobs status --no-mask-phi --format json restores PHI while keeping secret redaction active
    res_status_unmasked = runner.invoke(
        cli.app,
        ["jobs", "status", "STUDY-JOB-PHI", "B-PHI-1", "--no-mask-phi", "--format", "json"],
    )
    assert res_status_unmasked.exit_code == 0, res_status_unmasked.output
    assert "jane.doe@example.com" in res_status_unmasked.stdout
    assert "MRN-884422" in res_status_unmasked.stdout
    assert "sk-job-secret-token" not in res_status_unmasked.stdout  # pragma: allowlist secret
    assert "tok-job-secret-val" not in res_status_unmasked.stdout  # pragma: allowlist secret

    # 3. jobs wait WITHOUT --resolve-results still sanitizes JobStatus diagnostics by default
    res_wait_masked = runner.invoke(
        cli.app, ["jobs", "wait", "STUDY-JOB-PHI", "B-PHI-1", "--format", "json"]
    )
    assert res_wait_masked.exit_code == 0, res_wait_masked.output
    assert "jane.doe@example.com" not in res_wait_masked.stdout
    assert "MRN-884422" not in res_wait_masked.stdout
    assert "sk-job-secret-token" not in res_wait_masked.stdout  # pragma: allowlist secret
    assert "tok-job-secret-val" not in res_wait_masked.stdout  # pragma: allowlist secret

    # 4. jobs wait WITHOUT --resolve-results honors --no-mask-phi while redacting secrets
    res_wait_unmasked = runner.invoke(
        cli.app,
        ["jobs", "wait", "STUDY-JOB-PHI", "B-PHI-1", "--no-mask-phi", "--format", "json"],
    )
    assert res_wait_unmasked.exit_code == 0, res_wait_unmasked.output
    assert "jane.doe@example.com" in res_wait_unmasked.stdout
    assert "MRN-884422" in res_wait_unmasked.stdout
    assert "sk-job-secret-token" not in res_wait_unmasked.stdout  # pragma: allowlist secret
    assert "tok-job-secret-val" not in res_wait_unmasked.stdout  # pragma: allowlist secret

    # 5. jobs wait WITH --resolve-results also accepts --mask-phi and --no-mask-phi
    res_wait_res_unmasked = runner.invoke(
        cli.app,
        [
            "jobs",
            "wait",
            "STUDY-JOB-PHI",
            "B-PHI-1",
            "--resolve-results",
            "--no-mask-phi",
            "--format",
            "json",
        ],
    )
    assert res_wait_res_unmasked.exit_code == 0, res_wait_res_unmasked.output
    assert "jane.doe@example.com" in res_wait_res_unmasked.stdout
    assert "MRN-884422" in res_wait_res_unmasked.stdout
    assert "sk-job-secret-token" not in res_wait_res_unmasked.stdout  # pragma: allowlist secret
    assert "tok-job-secret-val" not in res_wait_res_unmasked.stdout  # pragma: allowlist secret


@pytest.mark.parametrize(
    ("policy", "extra_args", "expect_resolved_table"),
    [
        ("mock", [], True),
        ("mock", ["--no-resolve-results"], False),
        ("mock", ["--resolve-results"], True),
        ("if_result_url", [], True),
        ("if_result_url", ["--no-resolve-results"], False),
        ("if_result_url", ["--resolve-results"], True),
        ("never", [], False),
        ("never", ["--resolve-results"], True),
        ("never", ["--no-resolve-results"], False),
    ],
)
def test_jobs_wait_effective_resolution_policy_table_and_json(
    runner: CliRunner,
    sdk: MagicMock,
    policy: str,
    extra_args: list[str],
    expect_resolved_table: bool,
) -> None:
    """jobs wait aligns table columns with effective resolution policy and always emits JSON envelopes."""
    from imednet.config import ResultResolutionPolicy
    from imednet.utils.job_poller import JobFailedError, JobTimeoutError

    if policy == "mock":
        sdk.result_resolution_policy = MagicMock()
        sdk.config.result_resolution_policy = MagicMock()
    else:
        sdk.result_resolution_policy = ResultResolutionPolicy(policy)

    ok_job = JobStatus(
        batchId="BATCH-POL-OK",
        jobId="JOB-POL-OK",
        state="COMPLETED",
        progress=100,
        results={
            "total": 4,
            "success": 4,
            "failed": 0,
        },
        resultError="Minor warning",
    )
    sdk.poll_job.side_effect = None
    sdk.poll_job.return_value = ok_job

    # 1. Success in table mode
    res_table_ok = runner.invoke(cli.app, ["jobs", "wait", "STUDY", "BATCH-POL-OK", *extra_args])
    assert res_table_ok.exit_code == 0, res_table_ok.output
    assert "Batch ID" in res_table_ok.stdout
    assert "Date Finished" in res_table_ok.stdout
    if expect_resolved_table:
        assert "Total Records" in res_table_ok.stdout
        assert "Successful Records" in res_table_ok.stdout
        assert "Failed Records" in res_table_ok.stdout
        assert "Result Error" in res_table_ok.stdout
    else:
        assert "Total Records" not in res_table_ok.stdout
        assert "Successful Records" not in res_table_ok.stdout
        assert "Failed Records" not in res_table_ok.stdout
        assert "Result Error" not in res_table_ok.stdout

    # 2. Success in JSON mode always includes computed counts and resultError
    res_json_ok = runner.invoke(
        cli.app, ["jobs", "wait", "STUDY", "BATCH-POL-OK", "--format", "json", *extra_args]
    )
    assert res_json_ok.exit_code == 0, res_json_ok.output
    parsed_ok = json.loads(res_json_ok.stdout)
    assert parsed_ok["status"] == "complete"
    assert parsed_ok["items"][0]["totalRecords"] == 4
    assert parsed_ok["items"][0]["successfulRecords"] == 4
    assert parsed_ok["items"][0]["failedRecords"] == 0
    assert parsed_ok["items"][0]["resultError"] == "Minor warning"

    # 3. JobFailedError in table mode and JSON mode
    failed_job = JobStatus(
        batchId="BATCH-POL-FAIL",
        jobId="JOB-POL-FAIL",
        state="FAILED",
        totalRecords=3,
        successfulRecords=1,
        failedRecords=2,
        resultError="Two records failed",
    )
    sdk.poll_job.side_effect = JobFailedError(
        "Job BATCH-POL-FAIL failed with 2 rejected record(s)",
        failed_job,
    )

    res_table_fail = runner.invoke(
        cli.app, ["jobs", "wait", "STUDY", "BATCH-POL-FAIL", *extra_args]
    )
    assert res_table_fail.exit_code == 1
    assert "Job Error:" in res_table_fail.stderr
    if expect_resolved_table:
        assert "BATCH-POL-FAIL" in res_table_fail.stdout
        assert "Total Records" in res_table_fail.stdout
        assert "Failed Records" in res_table_fail.stdout
    else:
        assert res_table_fail.stdout == ""

    res_json_fail = runner.invoke(
        cli.app, ["jobs", "wait", "STUDY", "BATCH-POL-FAIL", "--format", "json", *extra_args]
    )
    assert res_json_fail.exit_code == 1
    assert "Job Error:" in res_json_fail.stderr
    parsed_fail = json.loads(res_json_fail.stdout)
    assert parsed_fail["status"] == "failed"
    assert parsed_fail["resource"] == "jobs"
    assert parsed_fail["items"][0]["batchId"] == "BATCH-POL-FAIL"
    assert parsed_fail["items"][0]["totalRecords"] == 3
    assert parsed_fail["items"][0]["successfulRecords"] == 1
    assert parsed_fail["items"][0]["failedRecords"] == 2
    assert parsed_fail["items"][0]["resultError"] == "Two records failed"

    # 4. Timeout in JSON mode always emits status="failed" envelope
    sdk.poll_job.side_effect = JobTimeoutError("Job BATCH-POL-TO timed out after 30s")
    res_json_to = runner.invoke(
        cli.app, ["jobs", "wait", "STUDY", "BATCH-POL-TO", "--format", "json", *extra_args]
    )
    assert res_json_to.exit_code == 1
    assert "Job Error:" in res_json_to.stderr
    parsed_to = json.loads(res_json_to.stdout)
    assert parsed_to["status"] == "failed"
    assert parsed_to["resource"] == "jobs"
    assert parsed_to["items"][0]["studyKey"] == "STUDY"
    assert parsed_to["items"][0]["batchId"] == "BATCH-POL-TO"
    assert parsed_to["items"][0]["state"] == "TIMEOUT"
