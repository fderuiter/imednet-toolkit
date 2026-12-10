"""Unit tests for shared CI verification runners (quality gates and package tests)."""

from __future__ import annotations

from pathlib import Path

import pytest
from scripts import run_package_tests, run_quality_gates

ROOT = Path(__file__).resolve().parents[2]


def test_quality_gates_loads_canonical_pins_and_builds_commands() -> None:
    pins = run_quality_gates.load_tool_pins(ROOT / "pyproject.toml")
    assert set(pins) == {"pre-commit", "pip-audit", "semgrep", "vulture", "pylint"}
    assert all(pins.values())

    default_cmds = run_quality_gates.build_commands(pins, python_executable="/usr/bin/python3")
    labels = [label for label, _ in default_cmds]
    assert labels == [
        "audit-dependencies",
        "semgrep",
        "vulture",
        "pylint-duplicate-code",
        "mypy",
        "model-stubs-check",
        "model-stubs-typecheck",
    ]
    cmd_map = dict(default_cmds)
    assert cmd_map["audit-dependencies"] == [
        "/usr/bin/python3",
        "scripts/audit_dependencies.py",
        "--pip-audit-spec",
        f"pip-audit=={pins['pip-audit']}",
    ]
    assert f"semgrep=={pins['semgrep']}" in cmd_map["semgrep"]
    assert f"vulture=={pins['vulture']}" in cmd_map["vulture"]
    assert f"pylint=={pins['pylint']}" in cmd_map["pylint-duplicate-code"]
    assert cmd_map["mypy"] == [
        "/usr/bin/python3",
        "-m",
        "mypy",
        "packages",
        "examples",
        "tests/typing/endpoint_contracts.py",
    ]
    assert cmd_map["model-stubs-check"] == [
        "/usr/bin/python3",
        "-m",
        "imednet.models.engine",
        "--check",
    ]
    assert cmd_map["model-stubs-typecheck"] == [
        "/usr/bin/python3",
        "-m",
        "imednet.models.engine",
        "--typecheck",
    ]

    with_pc = run_quality_gates.build_commands(
        pins, with_pre_commit=True, python_executable="/usr/bin/python3"
    )
    assert with_pc[0][0] == "pre-commit"
    assert f"pre-commit=={pins['pre-commit']}" in with_pc[0][1]
    assert "--show-diff-on-failure" in with_pc[0][1]


def test_quality_gates_fails_fast_on_command_failure_and_missing_pins(tmp_path: Path) -> None:
    executed: list[list[str]] = []

    def _fail_second(cmd, _cwd):
        executed.append(list(cmd))
        return 2 if len(executed) == 2 else 0

    rc = run_quality_gates.main([], runner=_fail_second, cwd=ROOT)
    assert rc == 2
    assert len(executed) == 2

    bad_toml = tmp_path / "pyproject.toml"
    bad_toml.write_text("[tool.hatch.envs.lint]\ndependencies = []\n", encoding="utf-8")
    assert run_quality_gates.main(["--pyproject", str(bad_toml)], runner=_fail_second) == 1


@pytest.mark.parametrize(
    ("package", "expected_cov", "expected_test_path", "forbidden_test_path"),
    [
        ("core", "--cov=imednet", "tests/unit/test_job_poller.py", None),
        (
            "plugins-workflows",
            "--cov=imednet_workflows",
            "tests/unit/test_airflow_state_provider.py",
            "tests/unit/test_job_poller.py",
        ),
        (
            "providers-airflow",
            "--cov=apache_airflow_providers_imednet",
            "tests/unit/test_airflow_operators.py",
            "tests/unit/test_airflow_state_provider.py",
        ),
        (
            "plugins-sinks",
            "--cov=imednet_sinks",
            "packages/plugins-sinks/tests/unit/test_sinks.py",
            None,
        ),
        (
            "plugins-tui",
            "--cov=imednet_tui",
            "packages/plugins-tui/tests/test_tui_plugin.py",
            None,
        ),
    ],
)
def test_package_tests_routes_all_five_packages_via_ast(
    package: str,
    expected_cov: str,
    expected_test_path: str,
    forbidden_test_path: str | None,
    tmp_path: Path,
) -> None:
    captured: list[tuple[list[str], dict[str, str]]] = []

    def _capture(cmd, _cwd, env):
        captured.append((list(cmd), dict(env)))
        return 0

    empty_wheel_dir = tmp_path / "empty-dist"
    rc = run_package_tests.main(
        ["--wheel-dir", str(empty_wheel_dir), package],
        cwd=ROOT,
        base_env={},
        runner=_capture,
    )
    assert rc == 0
    assert len(captured) == 1
    cmd, env = captured[0]
    assert expected_cov in cmd
    assert "--cov-fail-under=90" in cmd
    assert "--ignore=tests/live/" in cmd
    assert expected_test_path in cmd
    if forbidden_test_path is not None:
        assert forbidden_test_path not in cmd
    assert not any(not part.startswith("-") and "*" in part for part in cmd), (
        f"Expected concrete AST-routed test paths without globs: {cmd}"
    )
    assert "IMEDNET_TEST_WHEELS" not in env


def test_package_tests_rejects_unknown_package_sets_wheel_mode_and_propagates_exit_5(
    tmp_path: Path,
) -> None:
    called = False

    def _should_not_run(_cmd, _cwd, _env):
        nonlocal called
        called = True
        return 0

    assert (
        run_package_tests.main(["unknown-pkg"], cwd=tmp_path, base_env={}, runner=_should_not_run)
        == 1
    )
    assert not called

    assert (
        run_package_tests.main(
            ["--require-wheels", "core"], cwd=tmp_path, base_env={}, runner=_should_not_run
        )
        == 1
    )
    assert not called

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    (dist_dir / "imednet-1.2.0-py3-none-any.whl").write_bytes(b"wheel")

    seen_env: dict[str, str] = {}

    def _exit_5(_cmd, _cwd, env):
        seen_env.update(env)
        return 5

    rc = run_package_tests.main(
        ["--require-wheels", "core"], cwd=tmp_path, base_env={}, runner=_exit_5
    )
    assert rc == 5
    assert seen_env["IMEDNET_TEST_WHEELS"] == "1"
