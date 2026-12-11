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


def test_package_tests_sharding_partitions_deterministically_and_validates_bounds(
    tmp_path: Path,
) -> None:
    all_core_tests = run_package_tests.select_package_tests("core", repo_root=ROOT)
    assert len(all_core_tests) >= 4

    sharded_lists: list[list[str]] = []
    for shard_idx in range(1, 5):
        captured: list[list[str]] = []

        def _capture(cmd, _cwd, _env, *, _captured=captured):
            _captured.append(list(cmd))
            return 0

        rc = run_package_tests.main(
            [
                "--wheel-dir",
                str(tmp_path / "empty"),
                "--shard-index",
                str(shard_idx),
                "--shard-total",
                "4",
                "--cov-fail-under",
                "0",
                "core",
            ],
            cwd=ROOT,
            base_env={},
            runner=_capture,
        )
        assert rc == 0
        assert len(captured) == 1
        cmd = captured[0]
        assert "--cov=imednet" in cmd
        assert "--cov-fail-under=0" in cmd
        ignore_idx = cmd.index("--ignore=tests/live/")
        shard_tests = cmd[ignore_idx + 1 :]
        assert shard_tests
        sharded_lists.append(shard_tests)

    # Every test appears in exactly one shard and shards are balanced within +/- 1 file.
    combined = [t for shard in sharded_lists for t in shard]
    assert sorted(combined) == all_core_tests
    assert len(combined) == len(set(combined))
    sizes = [len(shard) for shard in sharded_lists]
    assert max(sizes) - min(sizes) <= 1

    called = False

    def _should_not_run(_cmd, _cwd, _env):
        nonlocal called
        called = True
        return 0

    # Reject mismatched or out-of-range shard arguments.
    for bad_args in (
        ["--shard-index", "1", "core"],
        ["--shard-total", "4", "core"],
        ["--shard-index", "0", "--shard-total", "4", "core"],
        ["--shard-index", "5", "--shard-total", "4", "core"],
        ["--shard-index", "1", "--shard-total", "0", "core"],
    ):
        assert (
            run_package_tests.main(
                bad_args,
                cwd=ROOT,
                base_env={},
                runner=_should_not_run,
            )
            == 1
        )
    assert not called

    # Empty shard returns 0 without invoking pytest.
    small_repo = tmp_path / "small_repo"
    (small_repo / "tests").mkdir(parents=True)
    (small_repo / "tests" / "test_only_one.py").write_text("import imednet\n", encoding="utf-8")
    rc_empty = run_package_tests.main(
        ["--shard-index", "2", "--shard-total", "4", "--cov-fail-under", "0", "core"],
        cwd=small_repo,
        base_env={},
        runner=_should_not_run,
    )
    assert rc_empty == 0
    assert not called


def test_install_and_verify_wheels_rejects_missing_or_empty_wheels(tmp_path: Path) -> None:
    """Missing wheel dir, empty wheel dir, or missing build_matrix distribution must fail."""
    from scripts import install_and_verify_wheels as wheel_verifier

    # Non-existent wheel dir fails
    assert (
        wheel_verifier.main(
            ["--wheel-dir", str(tmp_path / "missing"), "--build-matrix", '["core"]']
        )
        == 1
    )

    # Empty wheel dir fails (never exits green silently)
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    assert wheel_verifier.main(["--wheel-dir", str(dist_dir), "--build-matrix", '["core"]']) == 1

    # Partial wheel dir missing a distribution from build_matrix fails
    (dist_dir / "imednet-1.0.0-py3-none-any.whl").write_bytes(b"wheel")
    assert (
        wheel_verifier.main(
            [
                "--wheel-dir",
                str(dist_dir),
                "--build-matrix",
                '["core", "plugins-sinks"]',
                "--target-package",
                "plugins-sinks",
            ]
        )
        == 1
    )

    # Empty build_matrix fails
    assert wheel_verifier.main(["--wheel-dir", str(dist_dir), "--build-matrix", "[]"]) == 1


def test_install_and_verify_wheels_checks_install_and_site_packages_origin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify wheel install invocation and rejection of editable source-tree imports."""
    import subprocess

    from scripts import install_and_verify_wheels as wheel_verifier

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    core_whl = dist_dir / "imednet-1.0.0-py3-none-any.whl"
    sinks_whl = dist_dir / "imednet_plugins_sinks-1.0.0-py3-none-any.whl"
    core_whl.write_bytes(b"wheel")
    sinks_whl.write_bytes(b"wheel")

    site_packages = tmp_path / "venv" / "lib" / "python3.13" / "site-packages"
    repo_root = tmp_path / "repo"

    recorded_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(cmd))
        if cmd[0] == "uv":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        # Import probe for site-packages
        probe = cmd[-1]
        mod_name = "imednet_sinks" if "imednet_sinks" in probe else "imednet"
        resolved = site_packages / mod_name / "__init__.py"
        return subprocess.CompletedProcess(
            cmd, 0, stdout=f"{resolved}\n{site_packages}\n{site_packages}\n", stderr=""
        )

    monkeypatch.setattr(wheel_verifier.subprocess, "run", _fake_run)

    verified = wheel_verifier.install_and_verify(
        wheel_dir=dist_dir,
        build_matrix=["core", "plugins-sinks"],
        target_package="plugins-sinks",
        python_executable="/fake/python",
        repo_root=repo_root,
    )
    assert len(verified) == 2
    assert recorded_cmds[0][:7] == [
        "uv",
        "pip",
        "install",
        "--python",
        "/fake/python",
        "--force-reinstall",
        "--no-cache",
    ]
    assert "--no-deps" in recorded_cmds[0]
    assert str(core_whl) in recorded_cmds[0]
    assert str(sinks_whl) in recorded_cmds[0]

    # Editable source-tree import must be rejected
    def _fake_editable_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "uv":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        editable_path = repo_root / "packages" / "core" / "src" / "imednet" / "__init__.py"
        return subprocess.CompletedProcess(
            cmd, 0, stdout=f"{editable_path}\n{site_packages}\n{site_packages}\n", stderr=""
        )

    monkeypatch.setattr(wheel_verifier.subprocess, "run", _fake_editable_run)
    with pytest.raises(RuntimeError, match="editable source tree"):
        wheel_verifier.install_and_verify(
            wheel_dir=dist_dir,
            build_matrix=["core"],
            target_package="core",
            python_executable="/fake/python",
            repo_root=repo_root,
        )
