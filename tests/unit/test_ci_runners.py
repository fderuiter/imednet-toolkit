"""Unit tests for shared CI verification runners (quality gates and package tests)."""

from __future__ import annotations

from pathlib import Path

import pytest
from scripts import run_package_tests, run_quality_gates

ROOT = Path(__file__).resolve().parents[2]


def test_quality_gates_loads_canonical_pins_and_builds_commands() -> None:
    pins = run_quality_gates.load_tool_pins(ROOT / "pyproject.toml")
    assert set(pins) == {"pre-commit", "pip-audit", "semgrep", "vulture", "pylint", "zizmor"}
    assert all(pins.values())

    default_cmds = run_quality_gates.build_commands(pins, python_executable="/usr/bin/python3")
    labels = [label for label, _ in default_cmds]
    assert labels == [
        "ruff-baseline-ratchet",
        "audit-dependencies",
        "semgrep",
        "zizmor",
        "vulture",
        "pylint-duplicate-code",
        "mypy",
        "model-stubs-check",
        "model-stubs-typecheck",
    ]
    cmd_map = dict(default_cmds)
    assert cmd_map["ruff-baseline-ratchet"] == [
        "/usr/bin/python3",
        "scripts/check_ruff_baseline.py",
    ]
    assert cmd_map["audit-dependencies"] == [
        "/usr/bin/python3",
        "scripts/audit_dependencies.py",
    ]
    assert cmd_map["semgrep"] == [
        "/usr/bin/python3",
        "scripts/run_semgrep.py",
        "--config",
        ".github/semgrep/security-audit.yml",
        "packages",
        "scripts",
    ]
    assert "uvx" not in cmd_map["semgrep"]
    assert "p/security-audit" not in cmd_map["semgrep"]
    assert cmd_map["zizmor"] == [
        "uv",
        "run",
        "--locked",
        "--inexact",
        "--only-group",
        "zizmor",
        "zizmor",
        "--persona=auditor",
        "--offline",
        "--no-progress",
        "--collect",
        "workflows",
        "actions",
        "--",
        ".",
    ]
    assert cmd_map["vulture"][:7] == [
        "uv",
        "run",
        "--locked",
        "--inexact",
        "--only-group",
        "vulture",
        "vulture",
    ]
    assert cmd_map["pylint-duplicate-code"][:7] == [
        "uv",
        "run",
        "--locked",
        "--inexact",
        "--only-group",
        "pylint",
        "pylint",
    ]
    assert cmd_map["mypy"] == [
        "/usr/bin/python3",
        "-m",
        "mypy",
        "packages",
        "examples",
        "tests/typing/endpoint_contracts.py",
        "scripts",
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
    assert with_pc[0][1][:7] == [
        "uv",
        "run",
        "--locked",
        "--inexact",
        "--only-group",
        "pre-commit",
        "pre-commit",
    ]
    assert "--show-diff-on-failure" in with_pc[0][1]

    without_audit = run_quality_gates.build_commands(
        pins,
        skip_dependency_audit=True,
        python_executable="/usr/bin/python3",
    )
    assert [label for label, _ in without_audit] == [
        "ruff-baseline-ratchet",
        "semgrep",
        "zizmor",
        "vulture",
        "pylint-duplicate-code",
        "mypy",
        "model-stubs-check",
        "model-stubs-typecheck",
    ]

    executed_skip: list[list[str]] = []

    def _record_skip(cmd, _cwd):
        executed_skip.append(list(cmd))
        return 0

    assert run_quality_gates.main(["--skip-dependency-audit"], runner=_record_skip, cwd=ROOT) == 0
    assert len(executed_skip) == 8
    assert not any("scripts/audit_dependencies.py" in cmd for cmd in executed_skip)
    assert any("scripts/check_ruff_baseline.py" in cmd for cmd in executed_skip)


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

    partial_toml = tmp_path / "partial.toml"
    partial_toml.write_text(
        '[dependency-groups]\npre-commit = ["pre-commit==4.7.0"]\naudit = ["pip-audit==2.10.1"]\n',
        encoding="utf-8",
    )
    assert run_quality_gates.main(["--pyproject", str(partial_toml)], runner=_fail_second) == 1

    custom_dir = tmp_path / "custom"
    (custom_dir / ".github" / "requirements").mkdir(parents=True)
    custom_toml = custom_dir / "pyproject.toml"
    custom_toml.write_text(
        "[dependency-groups]\n"
        'pre-commit = ["pre-commit==4.9.0"]\n'
        'audit = ["pip-audit==2.11.0"]\n'
        'vulture = ["vulture==2.17"]\n'
        'pylint = ["pylint==4.2.0"]\n'
        'zizmor = ["zizmor==1.34.0"]\n',
        encoding="utf-8",
    )
    (custom_dir / ".github" / "requirements" / "semgrep-requirements.txt").write_text(
        "semgrep==1.190.0 \\\n    --hash=sha256:0123456789abcdef\n",
        encoding="utf-8",
    )
    assert run_quality_gates.load_tool_pins(custom_toml) == {
        "pre-commit": "4.9.0",
        "pip-audit": "2.11.0",
        "semgrep": "1.190.0",
        "vulture": "2.17",
        "pylint": "4.2.0",
        "zizmor": "1.34.0",
    }


def test_run_semgrep_syncs_with_require_hashes_and_reuses_hash_keyed_venv(tmp_path: Path) -> None:
    from scripts import run_semgrep

    req_file = tmp_path / "semgrep-requirements.txt"
    req_file.write_text(
        "semgrep==1.190.0 \\\n"
        "    --hash=sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n",
        encoding="utf-8",
    )
    rules_file = tmp_path / "security-audit.yml"
    rules_file.write_text("rules: []\n", encoding="utf-8")
    venv_root = tmp_path / "semgrep-venvs"

    recorded: list[list[str]] = []

    def _fake_runner(cmd: list[str], _cwd: Path) -> int:
        recorded.append(list(cmd))
        if cmd[:2] == ["uv", "venv"]:
            venv_dir = Path(cmd[-1])
            py_exe = run_semgrep._venv_executable(venv_dir, "python")
            py_exe.parent.mkdir(parents=True, exist_ok=True)
            py_exe.write_text("", encoding="utf-8")
        elif cmd[:3] == ["uv", "pip", "sync"]:
            venv_dir = Path(cmd[cmd.index("--python") + 1]).parents[1]
            sg_exe = run_semgrep._venv_executable(venv_dir, "semgrep")
            sg_exe.parent.mkdir(parents=True, exist_ok=True)
            sg_exe.write_text("", encoding="utf-8")
        return 0

    rc = run_semgrep.main(
        [
            "--requirements",
            str(req_file),
            "--config",
            str(rules_file),
            "--venv-root",
            str(venv_root),
            "packages",
            "scripts",
        ],
        runner=_fake_runner,
        cwd=tmp_path,
        python_executable="/usr/bin/python3",
    )
    assert rc == 0
    assert len(recorded) == 3
    assert recorded[0][:4] == ["uv", "venv", "--python", "/usr/bin/python3"]
    assert recorded[1][:3] == ["uv", "pip", "sync"]
    assert "--require-hashes" in recorded[1]
    assert str(req_file) in recorded[1]
    assert recorded[2][1:] == [
        "scan",
        "--config",
        str(rules_file),
        "--metrics",
        "off",
        "--error",
        "packages",
        "scripts",
    ]

    # Second run with unchanged requirements reuses the synced venv without re-syncing.
    recorded.clear()
    rc2 = run_semgrep.main(
        [
            "--requirements",
            str(req_file),
            "--config",
            str(rules_file),
            "--venv-root",
            str(venv_root),
        ],
        runner=_fake_runner,
        cwd=tmp_path,
        python_executable="/usr/bin/python3",
    )
    assert rc2 == 0
    assert len(recorded) == 1
    assert recorded[0][1] == "scan"

    # Modifying a single hash triggers a fresh hash-keyed venv sync with --require-hashes.
    req_file.write_text(
        "semgrep==1.190.0 \\\n"
        "    --hash=sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\n",
        encoding="utf-8",
    )
    recorded.clear()
    rc3 = run_semgrep.main(
        [
            "--requirements",
            str(req_file),
            "--config",
            str(rules_file),
            "--venv-root",
            str(venv_root),
        ],
        runner=_fake_runner,
        cwd=tmp_path,
        python_executable="/usr/bin/python3",
    )
    assert rc3 == 0
    assert len(recorded) == 3
    assert "--require-hashes" in recorded[1]


def test_run_semgrep_aborts_before_scan_on_sync_failure_and_rejects_invalid_inputs(
    tmp_path: Path,
) -> None:
    from scripts import run_semgrep

    req_file = tmp_path / "semgrep-requirements.txt"
    req_file.write_text(
        "semgrep==1.190.0 \\\n"
        "    --hash=sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n",
        encoding="utf-8",
    )
    rules_file = tmp_path / "security-audit.yml"
    rules_file.write_text("rules: []\n", encoding="utf-8")
    venv_root = tmp_path / "semgrep-venvs"

    recorded: list[list[str]] = []

    def _fail_sync(cmd: list[str], _cwd: Path) -> int:
        recorded.append(list(cmd))
        if cmd[:2] == ["uv", "venv"]:
            venv_dir = Path(cmd[-1])
            py_exe = run_semgrep._venv_executable(venv_dir, "python")
            py_exe.parent.mkdir(parents=True, exist_ok=True)
            py_exe.write_text("", encoding="utf-8")
            return 0
        if cmd[:3] == ["uv", "pip", "sync"]:
            return 2
        return 0

    rc = run_semgrep.main(
        [
            "--requirements",
            str(req_file),
            "--config",
            str(rules_file),
            "--venv-root",
            str(venv_root),
        ],
        runner=_fail_sync,
        cwd=tmp_path,
    )
    assert rc == 2
    assert len(recorded) == 2
    assert not any("scan" in cmd for cmd in recorded)

    # Reject remote ruleset references before invoking any subprocess.
    recorded.clear()
    for bad_config in (
        "p/security-audit",
        "r/python.lang.security",
        "https://semgrep.dev/c/p/security-audit",
        "auto",
        str(tmp_path / "missing.yml"),
    ):
        assert (
            run_semgrep.main(
                [
                    "--requirements",
                    str(req_file),
                    "--config",
                    bad_config,
                    "--venv-root",
                    str(venv_root),
                ],
                runner=_fail_sync,
                cwd=tmp_path,
            )
            == 1
        )
    assert not recorded

    # Reject unhashed requirements file before invoking uv pip sync.
    unhashed_req = tmp_path / "unhashed.txt"
    unhashed_req.write_text("semgrep==1.190.0\n", encoding="utf-8")
    assert (
        run_semgrep.main(
            [
                "--requirements",
                str(unhashed_req),
                "--config",
                str(rules_file),
                "--venv-root",
                str(venv_root),
            ],
            runner=_fail_sync,
            cwd=tmp_path,
        )
        == 1
    )
    assert not recorded

    # Reject storing the isolated scanner venv inside the workspace .venv directory.
    assert (
        run_semgrep.main(
            [
                "--requirements",
                str(req_file),
                "--config",
                str(rules_file),
                "--venv-root",
                str(tmp_path / ".venv" / "semgrep"),
            ],
            runner=_fail_sync,
            cwd=tmp_path,
        )
        == 1
    )
    assert not recorded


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


def test_select_shard_tests_balances_heavy_files_across_distinct_shards(tmp_path: Path) -> None:
    """Heavy test modules must be spread across distinct shards deterministically."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    # Create 8 files where the 4 heaviest happen to sit at indices 0, 4, 8, ... under
    # alphabetical sorting if not weight-balanced; verify each lands in a distinct shard.
    heavy_specs = {
        "tests/test_a0_heavy.py": "x = '" + ("a" * 50_000) + "'\n",
        "tests/test_a4_mypy.py": "import mypy\n",
        "tests/test_b0_sphinx.py": "import sphinx\n",
        "tests/test_b4_heavy.py": "y = '" + ("b" * 40_000) + "'\n",
    }
    light_specs = {f"tests/test_a{i}_light.py": "pass\n" for i in (1, 2, 3, 5, 6, 7, 8, 9)}
    all_specs = {**heavy_specs, **light_specs}
    for rel, content in all_specs.items():
        (tmp_path / rel).write_text(content, encoding="utf-8")

    ordered_paths = sorted(all_specs)
    shards = [
        run_package_tests.select_shard_tests(
            ordered_paths,
            shard_index=idx,
            shard_total=4,
            cwd=tmp_path,
        )
        for idx in range(1, 5)
    ]

    # Exact disjoint partition with +/- 1 file count balance.
    combined = [p for shard in shards for p in shard]
    assert sorted(combined) == ordered_paths
    assert len(combined) == len(set(combined))
    sizes = [len(shard) for shard in shards]
    assert max(sizes) - min(sizes) <= 1

    # Each of the 4 heaviest files must be assigned to a different shard.
    heavy_shard_indices = {
        idx for idx, shard in enumerate(shards) if any(p in heavy_specs for p in shard)
    }
    assert heavy_shard_indices == {0, 1, 2, 3}

    # Determinism across repeated invocations.
    assert shards == [
        run_package_tests.select_shard_tests(
            ordered_paths,
            shard_index=idx,
            shard_total=4,
            cwd=tmp_path,
        )
        for idx in range(1, 5)
    ]


def test_package_tests_all_mode_runs_all_five_packages_and_validates_flags(
    tmp_path: Path,
) -> None:
    captured: list[tuple[list[str], dict[str, str]]] = []

    def _capture(cmd, _cwd, env):
        captured.append((list(cmd), dict(env)))
        return 0

    empty_wheel_dir = tmp_path / "empty-dist"
    rc = run_package_tests.main(
        ["--all", "--wheel-dir", str(empty_wheel_dir)],
        cwd=ROOT,
        base_env={"PACKAGE": "core"},
        runner=_capture,
    )
    assert rc == 0
    assert len(captured) == 6
    expected_cov_flags = [
        "--cov=imednet",
        "--cov=imednet_workflows",
        "--cov=apache_airflow_providers_imednet",
        "--cov=imednet_sinks",
        "--cov=imednet_tui",
    ]
    for (cmd, env), expected_cov in zip(captured[:5], expected_cov_flags, strict=True):
        assert expected_cov in cmd
        assert "--cov-fail-under=90" in cmd
        assert "--ignore=tests/live/" in cmd
        assert "IMEDNET_TEST_WHEELS" not in env
    contracts_cmd, contracts_env = captured[5]
    assert not any(part.startswith("--cov") for part in contracts_cmd)
    assert "tests/unit/test_workspace_pep561_contracts.py" in contracts_cmd
    assert "IMEDNET_TEST_WHEELS" not in contracts_env

    # Wheel mode propagates to every package run and workspace contracts in --all mode.
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    (dist_dir / "imednet-1.2.0-py3-none-any.whl").write_bytes(b"wheel")
    wheel_runs: list[dict[str, str]] = []

    def _capture_wheel(_cmd, _cwd, env):
        wheel_runs.append(dict(env))
        return 0

    assert (
        run_package_tests.main(
            ["--all", "--require-wheels", "--wheel-dir", str(dist_dir)],
            cwd=ROOT,
            base_env={},
            runner=_capture_wheel,
        )
        == 0
    )
    assert len(wheel_runs) == 6
    assert all(env.get("IMEDNET_TEST_WHEELS") == "1" for env in wheel_runs)

    # Fails fast on the first failing package.
    fail_runs = 0

    def _fail_second(_cmd, _cwd, _env):
        nonlocal fail_runs
        fail_runs += 1
        return 3 if fail_runs == 2 else 0

    assert (
        run_package_tests.main(
            ["--all", "--wheel-dir", str(empty_wheel_dir)],
            cwd=ROOT,
            base_env={},
            runner=_fail_second,
        )
        == 3
    )
    assert fail_runs == 2

    # Rejects combining --all with positional package or sharding flags.
    called = False

    def _should_not_run(_cmd, _cwd, _env):
        nonlocal called
        called = True
        return 0

    for bad_args in (
        ["--all", "core"],
        ["--all", "--contracts"],
        ["--all", "--shard-index", "1", "--shard-total", "4"],
        ["--all", "--shard-index", "1"],
        ["--contracts", "core"],
        ["--contracts", "--shard-index", "1", "--shard-total", "4"],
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


def test_package_tests_contracts_mode_runs_shared_suite_without_coverage(tmp_path: Path) -> None:
    captured: list[tuple[list[str], dict[str, str]]] = []

    def _capture(cmd, _cwd, env):
        captured.append((list(cmd), dict(env)))
        return 0

    empty_wheel_dir = tmp_path / "empty-dist"
    rc = run_package_tests.main(
        ["--contracts", "--wheel-dir", str(empty_wheel_dir)],
        cwd=ROOT,
        base_env={},
        runner=_capture,
    )
    assert rc == 0
    assert len(captured) == 1
    cmd, env = captured[0]
    assert not any(part.startswith("--cov") for part in cmd)
    assert "--ignore=tests/live/" in cmd
    for contract_file in (
        "tests/unit/architecture/test_architecture.py",
        "tests/unit/test_pyproject_metadata.py",
        "tests/unit/test_workspace_dependency_ranges.py",
        "tests/unit/test_workspace_pep561_contracts.py",
    ):
        assert contract_file in cmd
    assert "IMEDNET_TEST_WHEELS" not in env

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    (dist_dir / "imednet-1.2.0-py3-none-any.whl").write_bytes(b"wheel")
    wheel_captured: list[dict[str, str]] = []

    def _capture_wheel(_cmd, _cwd, env):
        wheel_captured.append(dict(env))
        return 0

    assert (
        run_package_tests.main(
            ["--contracts", "--require-wheels", "--wheel-dir", str(dist_dir)],
            cwd=ROOT,
            base_env={},
            runner=_capture_wheel,
        )
        == 0
    )
    assert len(wheel_captured) == 1
    assert wheel_captured[0]["IMEDNET_TEST_WHEELS"] == "1"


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


def test_pyproject_coverage_paths_cover_all_workspace_packages() -> None:
    """[tool.coverage.paths] must map site-packages paths for every workspace package."""
    import tomllib

    from scripts.ci_plan import PACKAGE_COVERAGE_TARGETS

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    coverage_paths = pyproject.get("tool", {}).get("coverage", {}).get("paths", {})
    assert isinstance(coverage_paths, dict)

    for pkg_dir, module_name in PACKAGE_COVERAGE_TARGETS.items():
        assert module_name in coverage_paths, (
            f"Missing [tool.coverage.paths] entry for workspace package {pkg_dir!r} ({module_name!r})"
        )
        entries = coverage_paths[module_name]
        assert isinstance(entries, list) and len(entries) >= 2
        expected_source = f"packages/{pkg_dir}/src/{module_name}"
        assert entries[0] == expected_source, (
            f"[tool.coverage.paths].{module_name} must list canonical source {expected_source!r} first"
        )
        assert (ROOT / expected_source).is_dir()
        expected_wildcard = f"**/site-packages/{module_name}"
        assert expected_wildcard in entries, (
            f"[tool.coverage.paths].{module_name} must include portable wildcard {expected_wildcard!r}"
        )


def test_coverage_combine_and_report_remaps_wheel_site_packages_paths(tmp_path: Path) -> None:
    """coverage combine/report using pyproject.toml must remap wheel site-packages shard paths."""
    import os
    import subprocess
    import sys

    from coverage import CoverageData

    shard_dir = tmp_path / "coverage"
    shard_dir.mkdir()
    shard_py312 = shard_dir / "core-shard-1.cov"
    shard_py314 = shard_dir / "core-shard-2.cov"
    combined_cov = shard_dir / "combined.cov"

    wheel_init_py312 = (
        "/home/runner/work/imednet-toolkit/imednet-toolkit/"
        ".venv/lib/python3.12/site-packages/imednet/__init__.py"
    )
    wheel_init_py314 = (
        "/home/runner/work/imednet-toolkit/imednet-toolkit/"
        ".venv/lib/python3.14/site-packages/imednet/__init__.py"
    )

    data_1 = CoverageData(basename=str(shard_py312))
    data_1.add_lines({wheel_init_py312: [1]})
    data_1.write()

    data_2 = CoverageData(basename=str(shard_py314))
    data_2.add_lines({wheel_init_py314: [1]})
    data_2.write()

    env = dict(os.environ)
    env["COVERAGE_FILE"] = str(combined_cov)

    combine_result = subprocess.run(
        [sys.executable, "-m", "coverage", "combine", str(shard_py312), str(shard_py314)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert combine_result.returncode == 0, (
        f"coverage combine failed:\nstdout={combine_result.stdout}\nstderr={combine_result.stderr}"
    )

    combined_data = CoverageData(basename=str(combined_cov))
    combined_data.read()
    expected_canonical = str(
        (ROOT / "packages" / "core" / "src" / "imednet" / "__init__.py").resolve()
    )
    measured = {str(Path(path).resolve()) for path in combined_data.measured_files()}
    assert measured == {expected_canonical}

    report_result = subprocess.run(
        [sys.executable, "-m", "coverage", "report"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert report_result.returncode == 0, (
        f"coverage report failed:\nstdout={report_result.stdout}\nstderr={report_result.stderr}"
    )
    assert "No source for code" not in report_result.stdout
    assert "No source for code" not in report_result.stderr
    assert "packages/core/src/imednet/__init__.py" in report_result.stdout.replace("\\", "/")


def test_ruff_baseline_ratchet_passes_for_repo_pyproject() -> None:
    """The real repository pyproject.toml must pass the Ruff baseline ratchet check."""
    from scripts import check_ruff_baseline

    errors = check_ruff_baseline.check_ruff_baseline(
        pyproject_path=ROOT / "pyproject.toml",
        repo_root=ROOT,
    )
    assert errors == []
    assert check_ruff_baseline.main(["--pyproject", str(ROOT / "pyproject.toml")]) == 0


def test_ruff_baseline_ratchet_rejects_stale_new_global_and_wildcard_exemptions(
    tmp_path: Path,
) -> None:
    """Ratchet must fail on stale exemptions, new baseline files, global ignores, and wildcards."""
    from scripts import check_ruff_baseline

    src_dir = tmp_path / "packages" / "core" / "src" / "imednet"
    src_dir.mkdir(parents=True)
    legacy_rel = "packages/core/src/imednet/legacy.py"
    clean_rel = "packages/core/src/imednet/clean.py"
    long_line = "x = '" + ("a" * 110) + "'\n"
    (tmp_path / legacy_rel).write_text(long_line, encoding="utf-8")
    (tmp_path / clean_rel).write_text("x = 1\n", encoding="utf-8")

    allowed = {legacy_rel: frozenset({"E501"})}

    def _write_pyproject(
        *,
        select: list[str] | None = None,
        ignore: list[str] | None = None,
        per_file: dict[str, list[str]] | None = None,
    ) -> Path:
        sel = select if select is not None else ["E", "PL", "C901"]
        ign = ignore if ignore is not None else []
        pfi = per_file if per_file is not None else {legacy_rel: ["E501"]}
        pfi_lines = "\n".join(f'"{k}" = [{", ".join(f"{r!r}" for r in v)}]' for k, v in pfi.items())
        content = (
            "[tool.ruff]\n"
            "line-length = 100\n\n"
            "[tool.ruff.lint]\n"
            f"select = [{', '.join(f'{r!r}' for r in sel)}]\n"
            f"ignore = [{', '.join(f'{r!r}' for r in ign)}]\n\n"
            "[tool.ruff.lint.per-file-ignores]\n"
            f"{pfi_lines}\n"
        )
        cfg = tmp_path / "pyproject.toml"
        cfg.write_text(content, encoding="utf-8")
        return cfg

    # Active legacy exemption passes.
    cfg = _write_pyproject()
    assert (
        check_ruff_baseline.check_ruff_baseline(
            pyproject_path=cfg, repo_root=tmp_path, allowed_baseline=allowed
        )
        == []
    )

    # Ratcheting down (removing exemption once file is clean) passes without editing allowed.
    (tmp_path / legacy_rel).write_text("x = 1\n", encoding="utf-8")
    cfg_clean = _write_pyproject(per_file={})
    assert (
        check_ruff_baseline.check_ruff_baseline(
            pyproject_path=cfg_clean, repo_root=tmp_path, allowed_baseline=allowed
        )
        == []
    )

    # Stale per-file exemption fails once violations drop to zero.
    cfg_stale = _write_pyproject(per_file={legacy_rel: ["E501"]})
    stale_errors = check_ruff_baseline.check_ruff_baseline(
        pyproject_path=cfg_stale, repo_root=tmp_path, allowed_baseline=allowed
    )
    assert any("Stale Ruff complexity/line-length exemption" in err for err in stale_errors)

    # Restoring violation and adding a brand-new legacy file fails monotonic ratchet.
    (tmp_path / legacy_rel).write_text(long_line, encoding="utf-8")
    (tmp_path / clean_rel).write_text(long_line, encoding="utf-8")
    cfg_new_file = _write_pyproject(per_file={legacy_rel: ["E501"], clean_rel: ["E501"]})
    new_file_errors = check_ruff_baseline.check_ruff_baseline(
        pyproject_path=cfg_new_file, repo_root=tmp_path, allowed_baseline=allowed
    )
    assert any(
        "New legacy Ruff complexity/line-length exemption is forbidden" in err
        for err in new_file_errors
    )

    # Reintroducing global ignores or dropping C901 fails.
    cfg_global = _write_pyproject(select=["E", "PL"], ignore=["PLR0911", "E501", "PLR0917", "ANN"])
    global_errors = check_ruff_baseline.check_ruff_baseline(
        pyproject_path=cfg_global, repo_root=tmp_path, allowed_baseline=allowed
    )
    assert any("C901" in err for err in global_errors)
    assert any("Forbidden complexity/line-length/dead rules" in err for err in global_errors)

    # Wildcard package ignore fails.
    cfg_wildcard = _write_pyproject(per_file={"packages/core/**/*.py": ["E501"]})
    wildcard_errors = check_ruff_baseline.check_ruff_baseline(
        pyproject_path=cfg_wildcard, repo_root=tmp_path, allowed_baseline=allowed
    )
    assert any("Wildcard package exemption" in err for err in wildcard_errors)


def test_ruff_enforces_complexity_and_line_length_on_new_package_src_file() -> None:
    """Root pyproject.toml must reject C901, PLR0911-0917, and E501 in new package src files."""
    import json
    import subprocess

    from scripts.check_ruff_baseline import _resolve_ruff_executable

    sample_code = (
        '"""Synthetic module verifying complexity and line-length enforcement."""\n\n'
        "def too_complex(a, b, c, d, e, f):\n"
        '    """Trigger C901, PLR0911, PLR0912, PLR0913, PLR0915, PLR0917, and E501."""\n'
        f"    long_text = '{'x' * 105}'\n"
        "    if a == 1:\n        return 1\n"
        "    if a == 2:\n        return 2\n"
        "    if a == 3:\n        return 3\n"
        "    if a == 4:\n        return 4\n"
        "    if a == 5:\n        return 5\n"
        "    if a == 6:\n        return 6\n"
        "    if a == 7:\n        return 7\n"
        "    if a == 8:\n        return 8\n"
        "    if a == 9:\n        return 9\n"
        "    if a == 10:\n        return 10\n"
        "    if a == 11:\n        return 11\n"
        "    if a == 12:\n        return 12\n"
        "    if a == 13:\n        return 13\n"
        + "".join(f"    v{i} = {i}\n" for i in range(52))
        + "    return (long_text, b, c, d, e, f, v0)\n"
    )
    ruff_bin = _resolve_ruff_executable()
    proc = subprocess.run(
        [
            ruff_bin,
            "check",
            "--config",
            str(ROOT / "pyproject.toml"),
            "--stdin-filename",
            str(ROOT / "packages" / "core" / "src" / "imednet" / "_synthetic_new_module.py"),
            "--output-format",
            "json",
            "-",
        ],
        input=sample_code,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    codes = {item["code"] for item in json.loads(proc.stdout)}
    assert {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915", "PLR0917"} <= codes


def test_fast_hygiene_checks_builds_ordered_commands_and_runs_in_sequence(
    tmp_path: Path,
) -> None:
    """Fast hygiene runner must execute hygiene scripts, validate_docs checks, and Quick Start in order."""
    from scripts import run_fast_hygiene_checks

    commands = run_fast_hygiene_checks.build_script_commands(python_executable="/usr/bin/python3")
    assert commands == [
        ("lint-readme", ["/usr/bin/python3", "scripts/lint_readme.py"]),
        ("check-root-files", ["/usr/bin/python3", "scripts/check_root_files.py"]),
        ("validate-release-notes", ["/usr/bin/python3", "scripts/validate_release_notes.py"]),
    ]
    assert run_fast_hygiene_checks.VALIDATE_DOCS_CHECKS == (
        "check_documented_extras",
        "check_packages_registered",
        "check_readme_github_pages_routes",
        "check_pypi_installs",
        "check_cli_snippets",
    )

    events: list[str] = []

    def _runner(cmd, _cwd):
        events.append(f"script:{cmd[-1]}")
        return 0

    docs_checks = [
        (name, lambda n=name: events.append(f"docs:{n}") or False)
        for name in run_fast_hygiene_checks.VALIDATE_DOCS_CHECKS
    ]

    def _quickstart(readme_path: Path) -> int:
        events.append(f"quickstart:{readme_path.name}")
        return 0

    rc = run_fast_hygiene_checks.main(
        [],
        runner=_runner,
        docs_checks=docs_checks,
        quickstart_runner=_quickstart,
        cwd=tmp_path,
    )
    assert rc == 0
    assert events == [
        "script:scripts/lint_readme.py",
        "script:scripts/check_root_files.py",
        "script:scripts/validate_release_notes.py",
        "docs:check_documented_extras",
        "docs:check_packages_registered",
        "docs:check_readme_github_pages_routes",
        "docs:check_pypi_installs",
        "docs:check_cli_snippets",
        "quickstart:README.md",
    ]


def test_fast_hygiene_checks_propagates_failures_fail_fast(tmp_path: Path) -> None:
    """Any failing script, validate_docs check, or Quick Start step must stop execution and return non-zero."""
    from scripts import run_fast_hygiene_checks

    # 1. Script failure stops before remaining scripts, docs checks, and Quick Start.
    script_events: list[str] = []

    def _fail_second_script(cmd, _cwd):
        script_events.append(cmd[-1])
        return 2 if len(script_events) == 2 else 0

    docs_called = False
    quickstart_called = False

    def _should_not_run_docs() -> bool:
        nonlocal docs_called
        docs_called = True
        return False

    def _should_not_run_quickstart(_readme: Path) -> int:
        nonlocal quickstart_called
        quickstart_called = True
        return 0

    rc = run_fast_hygiene_checks.main(
        [],
        runner=_fail_second_script,
        docs_checks=[("check_documented_extras", _should_not_run_docs)],
        quickstart_runner=_should_not_run_quickstart,
        cwd=tmp_path,
    )
    assert rc == 2
    assert script_events == ["scripts/lint_readme.py", "scripts/check_root_files.py"]
    assert not docs_called
    assert not quickstart_called

    # 2. validate_docs failure stops before remaining docs checks and Quick Start.
    docs_events: list[str] = []

    def _ok_script(_cmd, _cwd):
        return 0

    def _docs_pass() -> bool:
        docs_events.append("first")
        return False

    def _docs_fail() -> bool:
        docs_events.append("second")
        return True

    def _docs_never() -> bool:
        docs_events.append("third")
        return False

    rc_docs = run_fast_hygiene_checks.main(
        [],
        runner=_ok_script,
        docs_checks=[("first", _docs_pass), ("second", _docs_fail), ("third", _docs_never)],
        quickstart_runner=_should_not_run_quickstart,
        cwd=tmp_path,
    )
    assert rc_docs == 1
    assert docs_events == ["first", "second"]
    assert not quickstart_called

    # 3. Quick Start failure propagates non-zero exit code.
    rc_qs = run_fast_hygiene_checks.main(
        [],
        runner=_ok_script,
        docs_checks=[("first", lambda: False)],
        quickstart_runner=lambda _readme: 3,
        cwd=tmp_path,
    )
    assert rc_qs == 3


def test_fast_hygiene_checks_enforces_quickstart_simulation_mode(tmp_path: Path) -> None:
    """Quick Start check must reject missing snippets, missing simulation_mode=True, and runtime errors."""
    from scripts import run_fast_hygiene_checks

    # Missing python code fence
    missing_readme = tmp_path / "README_missing.md"
    missing_readme.write_text("# Demo\nNo python snippet here.\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Quick Start python snippet not found"):
        run_fast_hygiene_checks.extract_readme_quickstart_snippet(missing_readme)
    assert run_fast_hygiene_checks.run_readme_quickstart(missing_readme) == 1

    # Missing simulation_mode=True must fail BEFORE executing the snippet
    side_effect_marker = tmp_path / "should_not_exist.txt"
    unsafe_readme = tmp_path / "README_unsafe.md"
    unsafe_readme.write_text(
        "# Demo\n```python\n"
        f"from pathlib import Path\nPath({str(side_effect_marker)!r}).write_text('ran')\n"
        "```\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="simulation_mode=True"):
        run_fast_hygiene_checks.extract_readme_quickstart_snippet(unsafe_readme)
    assert run_fast_hygiene_checks.run_readme_quickstart(unsafe_readme) == 1
    assert not side_effect_marker.exists()

    # Runtime exception inside Quick Start snippet returns non-zero
    failing_readme = tmp_path / "README_failing.md"
    failing_readme.write_text(
        "# Demo\n```python\nsimulation_mode=True\nraise RuntimeError('boom')\n```\n",
        encoding="utf-8",
    )
    assert run_fast_hygiene_checks.run_readme_quickstart(failing_readme) == 1

    # Valid snippet with simulation_mode=True executes cleanly and returns 0
    valid_marker = tmp_path / "executed.txt"
    valid_readme = tmp_path / "README.md"
    valid_readme.write_text(
        "# Demo\n```python\n"
        "cfg = dict(simulation_mode=True)\n"
        f"from pathlib import Path\nPath({str(valid_marker)!r}).write_text(str(cfg['simulation_mode']))\n"
        "```\n",
        encoding="utf-8",
    )
    assert run_fast_hygiene_checks.run_readme_quickstart(valid_readme) == 0
    assert valid_marker.read_text(encoding="utf-8") == "True"
