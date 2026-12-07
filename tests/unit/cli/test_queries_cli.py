"""Unit tests for ``imednet queries list`` local status filtering and PHI masking."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock

import pytest

from imednet import cli
from imednet.models.queries import Query


def _run_queries_cli(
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
def _queries_cli_env(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("IMEDNET_API_KEY", "test-key")  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "test-secret")  # pragma: allowlist secret
    yield


def test_queries_list_simulation_status_flag_and_filter_expression(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify --status OPEN and -f status==OPEN succeed in simulation mode with exit code 0."""
    code_flag, out_flag, err_flag = _run_queries_cli(
        capsys,
        ["queries", "list", "DEMO-STUDY", "--status", "OPEN", "--simulation", "--format", "json"],
    )
    assert code_flag == 0, err_flag
    payload_flag = json.loads(out_flag)
    assert payload_flag["resource"] == "queries"
    assert payload_flag["count"] == 2
    assert all("status" not in item for item in payload_flag["items"])
    assert {item["annotationId"] for item in payload_flag["items"]} == {701, 702}

    code_expr, out_expr, err_expr = _run_queries_cli(
        capsys,
        [
            "queries",
            "list",
            "DEMO-STUDY",
            "-f",
            "subjectKey==SUBJ-001",
            "-f",
            "status==OPEN",
            "--simulation",
            "--format",
            "json",
        ],
    )
    assert code_expr == 0, err_expr
    payload_expr = json.loads(out_expr)
    assert payload_expr["count"] == 2
    assert {item["annotationId"] for item in payload_expr["items"]} == {701, 702}

    code_closed, out_closed, err_closed = _run_queries_cli(
        capsys,
        ["queries", "list", "DEMO-STUDY", "--status", "CLOSED", "--simulation", "--format", "json"],
    )
    assert code_closed == 0, err_closed
    assert json.loads(out_closed)["count"] == 0


def test_queries_list_compound_status_kwargs_and_phi_masking(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify combining --status and -f status!=... merges predicates and masks PHI by default."""
    captured_kwargs: dict[str, Any] = {}

    def _fake_list(study_key: str, **kwargs: Any) -> list[Query]:
        captured_kwargs["study_key"] = study_key
        captured_kwargs.update(kwargs)
        return [
            Query.model_validate(
                {
                    "annotationId": 901,
                    "studyKey": study_key,
                    "subjectKey": "SUBJ-001",
                    "variable": "BRTHDTC",
                    "status": "OPEN",
                    "description": "Verify patient_name=Jane_Doe ssn=123-45-6789 on form",
                    "dateCreated": "2026-02-01",
                }
            )
        ]

    mock_sdk = MagicMock()
    mock_sdk.queries.list.side_effect = _fake_list
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda: mock_sdk)

    code, out, err = _run_queries_cli(
        capsys,
        [
            "queries",
            "list",
            "DEMO-STUDY",
            "--status",
            "open",
            "-f",
            "subjectKey==SUBJ-001",
            "-f",
            "status!=CLOSED",
            "--no-interactive",
        ],
    )
    assert code == 0, err
    assert captured_kwargs["study_key"] == "DEMO-STUDY"
    assert captured_kwargs["subjectKey"] == ("==", "SUBJ-001")
    assert captured_kwargs["status"] == [("==", "OPEN"), ("!=", "CLOSED")]
    assert "Jane_Doe" not in out
    assert "123-45-6789" not in out


def test_queries_list_rejects_invalid_status_and_path_traversal(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify invalid status filters and unsafe study_key segments fail before SDK calls."""
    sdk_called = False

    def _unexpected_sdk() -> Any:
        nonlocal sdk_called
        sdk_called = True
        raise AssertionError("SDK must not be initialized on preflight failure")

    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", _unexpected_sdk)

    code_flag, _, err_flag = _run_queries_cli(
        capsys,
        ["queries", "list", "DEMO-STUDY", "--status", "INVALID"],
    )
    assert code_flag == 2
    assert "INVALID" in err_flag
    assert not sdk_called

    code_filter, _, err_filter = _run_queries_cli(
        capsys,
        ["queries", "list", "DEMO-STUDY", "-f", "status==INVALID"],
    )
    assert code_filter == 1
    assert "Invalid status" in err_filter
    assert not sdk_called

    code_op, _, err_op = _run_queries_cli(
        capsys,
        ["queries", "list", "DEMO-STUDY", "-f", "status>OPEN"],
    )
    assert code_op == 1
    assert "Unsupported operator" in err_op
    assert not sdk_called

    code_path, _, err_path = _run_queries_cli(
        capsys,
        ["queries", "list", "../DEMO-STUDY", "--status", "OPEN"],
    )
    assert code_path == 1
    assert "study_key" in err_path
    assert not sdk_called

    code_mixed_or, _, err_mixed_or = _run_queries_cli(
        capsys,
        ["queries", "list", "DEMO-STUDY", "-f", "status==OPEN,variable==V_AGE"],
    )
    assert code_mixed_or == 1
    assert "Cannot combine client-side 'status' filter" in err_mixed_or
    assert not sdk_called
