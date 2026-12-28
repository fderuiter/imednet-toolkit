"""Offline SimulationTransport verification suite for basic tutorials, custom retry, and showcase.js snippets."""

from __future__ import annotations

import logging
import runpy
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from scripts.validate_showcases import (
    SHOWCASE_EXPECTED_SDK_SCENARIOS,
    extract_showcase_sdk_snippets,
)

from imednet import ImednetSDK
from imednet.cli import app
from imednet.datadict import DataDictionary
from imednet.errors import ConfigurationError
from imednet.models.forms import Form
from imednet.models.queries import Query
from imednet.models.record_revisions import RecordRevision
from imednet.models.records import Record
from imednet.models.studies import Study
from imednet.models.variables import Variable
from imednet.simulation import SimulationTransport
from imednet.simulation.state import get_default_simulation_state

REPO_ROOT = Path(__file__).resolve().parents[2]
BASIC_EXAMPLES_DIR = REPO_ROOT / "examples" / "basic"
BASIC_EXAMPLE_SCRIPTS = sorted(BASIC_EXAMPLES_DIR.glob("*.py"))


@pytest.fixture(autouse=True)
def _reset_simulation_state() -> Iterator[None]:
    """Reset shared default SimulationState and root logger state before and after each test."""
    root_logger = logging.getLogger()
    saved_handlers = list(root_logger.handlers)
    saved_level = root_logger.level
    get_default_simulation_state().reset()
    yield
    get_default_simulation_state().reset()
    root_logger.handlers = saved_handlers
    root_logger.setLevel(saved_level)


def test_basic_examples_inventory() -> None:
    """Ensure all nine basic tutorial scripts are discovered."""
    assert len(BASIC_EXAMPLE_SCRIPTS) == 9


@pytest.mark.parametrize(
    "script_path",
    BASIC_EXAMPLE_SCRIPTS,
    ids=lambda p: p.name,
)
def test_basic_tutorial_scripts_execute_under_simulation_transport(
    script_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Run each examples/basic/*.py script offline via SimulationTransport without TypeError or ConfigurationError."""
    monkeypatch.chdir(tmp_path)
    for env_key in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_BASE_URL",
        "IMEDNET_STUDY_KEY",
    ):
        monkeypatch.delenv(env_key, raising=False)
    monkeypatch.setenv("IMEDNET_SIMULATION_MODE", "true")

    transport = SimulationTransport(state=get_default_simulation_state())
    original_init = ImednetSDK.__init__

    def _patched_init(self: ImednetSDK, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("transport", transport)
        kwargs.setdefault("simulation_mode", True)
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(ImednetSDK, "__init__", _patched_init)

    capsys.readouterr()
    try:
        runpy.run_path(str(script_path), run_name="__main__")
    except (TypeError, ConfigurationError, SystemExit) as exc:
        pytest.fail(
            f"{script_path.name} failed under SimulationTransport: {type(exc).__name__}: {exc}"
        )

    captured = capsys.readouterr()
    assert captured.out.strip(), f"Expected non-empty stdout from {script_path.name}"


def test_custom_retry_script_executes_under_simulation_mode(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify examples/custom_retry.py passes RetryConfig and succeeds offline across repeated runs."""
    custom_retry_path = REPO_ROOT / "examples" / "custom_retry.py"
    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
    monkeypatch.setenv("IMEDNET_SIMULATION_MODE", "true")

    for _ in range(2):
        capsys.readouterr()
        try:
            runpy.run_path(str(custom_retry_path), run_name="__main__")
        except (TypeError, ConfigurationError, SystemExit) as exc:
            pytest.fail(f"custom_retry.py failed offline: {type(exc).__name__}: {exc}")

        captured = capsys.readouterr()
        assert "Request succeeded" in captured.out


@pytest.mark.parametrize("scenario", SHOWCASE_EXPECTED_SDK_SCENARIOS)
def test_showcase_js_sdk_snippets_execute_under_simulation_transport(
    scenario: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Execute each SNIPPETS.sdk template from docs/_static/showcase.js with SimulationTransport."""
    for env_key in ("IMEDNET_API_KEY", "IMEDNET_SECURITY_KEY", "IMEDNET_BASE_URL"):
        monkeypatch.delenv(env_key, raising=False)

    showcase_js = REPO_ROOT / "docs" / "_static" / "showcase.js"
    snippets, errs = extract_showcase_sdk_snippets(showcase_js)
    assert not errs, f"Unexpected showcase.js extraction errors: {errs}"

    transport = SimulationTransport(state=get_default_simulation_state())
    original_init = ImednetSDK.__init__

    def _patched_init(self: ImednetSDK, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("transport", transport)
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(ImednetSDK, "__init__", _patched_init)

    namespace: dict[str, Any] = {"__name__": "__showcase_test__"}
    capsys.readouterr()
    exec(compile(snippets[scenario], f"showcase.js:{scenario}", "exec"), namespace)
    capsys.readouterr()

    if scenario == "datadict":
        dd = namespace.get("datadict")
        assert isinstance(dd, DataDictionary) and len(dd.forms) > 0
        assert namespace.get("issues") == []
        return

    if scenario == "vpat":
        principles = namespace.get("principles")
        assert isinstance(principles, list) and len(principles) == 4
        return

    expected_models: dict[str, type[object]] = {
        "records": Record,
        "studies": Study,
        "forms": Form,
        "variables": Variable,
        "queries": Query,
        "audit": RecordRevision,
    }
    items = namespace.get(scenario)
    assert isinstance(items, list) and len(items) > 0
    assert all(isinstance(item, expected_models[scenario]) for item in items)
    if scenario == "records":
        df = namespace.get("df")
        assert df is not None and len(df) > 0
    elif scenario == "audit":
        validated_chain = namespace.get("validated_chain")
        assert isinstance(validated_chain, list) and len(validated_chain) > 0


def test_documented_cli_query_scope_filter_succeeds_in_simulation(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify the documented Query target-scope CLI filter in docs/reference/cli_behavior.rst returns matching queries."""
    monkeypatch.setenv("IMEDNET_SIMULATION_MODE", "true")
    monkeypatch.setenv("IMEDNET_NON_INTERACTIVE", "1")
    capsys.readouterr()
    app(
        [
            "queries",
            "list",
            "STUDY",
            "--filter",
            "type==record,type==question",
            "--sort",
            "annotationId,desc",
        ]
    )
    out, _ = capsys.readouterr()
    assert "Check vital sign measurement." in out
    assert "Please verify demographic details." in out


def test_documented_cli_subject_data_succeeds_across_studies_in_simulation(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify imednet subject-data returns linked visits, records, and queries across Studies."""
    import json

    pytest.importorskip("imednet_workflows")
    for study_key, subj_key in (("DEMO-STUDY", "SUBJ-001"), ("STUDY", "SUB1")):
        capsys.readouterr()
        app(["subject-data", study_key, subj_key, "--simulation", "--format", "json"])
        out, err = capsys.readouterr()
        assert err == ""
        payload = json.loads(out)
        assert payload["status"] == "complete"
        assert payload["count"] == 1
        item = payload["items"][0]
        assert len(item["visits"]) >= 2
        assert len(item["records"]) >= 2
        assert len(item["queries"]) >= 2


@pytest.mark.parametrize("study_key", ["DEMO-STUDY", "STUDY", "MY_STUDY"])
def test_post_register_subjects_example_succeeds_across_studies_in_simulation(
    study_key: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify examples/post_register_subjects.py resolves active sites across simulated studies."""
    pytest.importorskip("imednet_workflows")
    for env_key in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_BASE_URL",
        "IMEDNET_SITE_NAME",
    ):
        monkeypatch.delenv(env_key, raising=False)
    monkeypatch.setenv("IMEDNET_STUDY_KEY", study_key)
    monkeypatch.setenv("IMEDNET_SIMULATION_MODE", "true")

    script_path = REPO_ROOT / "examples" / "post_register_subjects.py"
    capsys.readouterr()
    runpy.run_path(str(script_path), run_name="__main__")
    out, err = capsys.readouterr()
    assert err == ""
    assert "Registered 2 subjects." in out


def test_post_register_subjects_example_preserves_site_in_live_mode_and_honors_override(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ensure live runs never rewrite siteName unless IMEDNET_SITE_NAME is explicitly set."""
    pytest.importorskip("imednet_workflows")
    from types import SimpleNamespace

    from imednet_workflows.register_subjects import RegisterSubjectsWorkflow

    captured_requests: list[Any] = []
    sites_listed = False

    class _DummySites:
        def list(self, _study_key: str) -> list[Any]:
            nonlocal sites_listed
            sites_listed = True
            return []

    class _DummySDK:
        def __init__(self, **_kwargs: Any) -> None:
            self.config = SimpleNamespace(simulation_mode=False)
            self.sites = _DummySites()

        def __enter__(self) -> _DummySDK:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

    def _fake_register(self: Any, *, study_key: str, subjects: list[Any]) -> dict[str, Any]:
        captured_requests.extend(subjects)
        return {"study_key": study_key, "count": len(subjects)}

    monkeypatch.setattr("imednet.ImednetSDK", _DummySDK)
    monkeypatch.setattr(RegisterSubjectsWorkflow, "register_subjects", _fake_register)
    monkeypatch.delenv("IMEDNET_SITE_NAME", raising=False)
    monkeypatch.setenv("IMEDNET_STUDY_KEY", "STUDY")

    script_path = REPO_ROOT / "examples" / "post_register_subjects.py"
    capsys.readouterr()
    runpy.run_path(str(script_path), run_name="__main__")
    assert not sites_listed
    assert [req.site_name for req in captured_requests] == ["North Site", "North Site"]

    captured_requests.clear()
    monkeypatch.setenv("IMEDNET_SITE_NAME", "Custom Site")
    capsys.readouterr()
    runpy.run_path(str(script_path), run_name="__main__")
    assert not sites_listed
    assert [req.site_name for req in captured_requests] == ["Custom Site", "Custom Site"]


@pytest.mark.parametrize(
    ("study_key", "expected_site"),
    [("DEMO-STUDY", "North Site"), ("STUDY", "SITE"), ("MY_STUDY", "Main Site")],
)
def test_queries_by_site_example_succeeds_across_studies_in_simulation(
    study_key: str,
    expected_site: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify examples/workflows/queries_by_site.py resolves the study's site and finds queries."""
    pytest.importorskip("imednet_workflows")
    for env_key in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_BASE_URL",
        "IMEDNET_SITE_NAME",
    ):
        monkeypatch.delenv(env_key, raising=False)
    monkeypatch.setenv("IMEDNET_STUDY_KEY", study_key)
    monkeypatch.setenv("IMEDNET_SIMULATION_MODE", "true")

    script_path = REPO_ROOT / "examples" / "workflows" / "queries_by_site.py"
    capsys.readouterr()
    runpy.run_path(str(script_path), run_name="__main__")
    out, err = capsys.readouterr()
    assert err == ""
    assert f"Queries for site {expected_site}: 2" in out


@pytest.mark.parametrize(
    ("study_key", "expected_subject"),
    [("DEMO-STUDY", "SUBJ-001"), ("STUDY", "SUB1"), ("MY_STUDY", "SUB1")],
)
def test_subject_data_example_succeeds_across_studies_in_simulation(
    study_key: str,
    expected_subject: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify examples/workflows/subject_data.py resolves the study's subject and prints details."""
    pytest.importorskip("imednet_workflows")
    for env_key in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_BASE_URL",
        "IMEDNET_SUBJECT_KEY",
    ):
        monkeypatch.delenv(env_key, raising=False)
    monkeypatch.setenv("IMEDNET_STUDY_KEY", study_key)
    monkeypatch.setenv("IMEDNET_SIMULATION_MODE", "true")

    script_path = REPO_ROOT / "examples" / "workflows" / "subject_data.py"
    capsys.readouterr()
    runpy.run_path(str(script_path), run_name="__main__")
    out, err = capsys.readouterr()
    assert err == ""
    assert expected_subject in out
    assert "Subject Details:\nNone" not in out
    assert "Visits (2):" in out
    assert "Records (3):" in out
    assert "Queries (2):" in out


def test_workflow_examples_fall_back_when_study_has_no_sites_or_subjects(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ensure workflow examples fall back to SITE and SUB1 when a study has no sites/subjects."""
    pytest.importorskip("imednet_workflows")
    from imednet.endpoints.sites import SitesEndpoint
    from imednet.endpoints.subjects import SubjectsEndpoint

    for env_key in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_BASE_URL",
        "IMEDNET_SITE_NAME",
        "IMEDNET_SUBJECT_KEY",
    ):
        monkeypatch.delenv(env_key, raising=False)
    monkeypatch.setenv("IMEDNET_STUDY_KEY", "DEMO-STUDY")
    monkeypatch.setenv("IMEDNET_SIMULATION_MODE", "true")
    monkeypatch.setattr(SitesEndpoint, "list", lambda _self, *_a, **_kw: iter(()))
    monkeypatch.setattr(SubjectsEndpoint, "list", lambda _self, *_a, **_kw: iter(()))

    capsys.readouterr()
    runpy.run_path(
        str(REPO_ROOT / "examples" / "workflows" / "queries_by_site.py"),
        run_name="__main__",
    )
    out, err = capsys.readouterr()
    assert err == ""
    assert "Queries for site SITE: 0" in out

    capsys.readouterr()
    runpy.run_path(
        str(REPO_ROOT / "examples" / "workflows" / "subject_data.py"),
        run_name="__main__",
    )
    out, err = capsys.readouterr()
    assert err == ""
    assert "Subject Details:\nNone" in out


def test_cli_subjects_register_demo_study_sample_payload_in_simulation(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify imednet subjects register DEMO-STUDY succeeds with sample_subjects.json in simulation."""
    monkeypatch.setenv("IMEDNET_NON_INTERACTIVE", "1")
    sample_path = REPO_ROOT / "examples" / "register_subjects_input" / "sample_subjects.json"
    capsys.readouterr()
    app(
        [
            "subjects",
            "register",
            "DEMO-STUDY",
            "--file",
            str(sample_path),
            "--simulation",
        ]
    )
    out, err = capsys.readouterr()
    assert err == ""
    assert out.strip()
