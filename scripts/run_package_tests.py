#!/usr/bin/env python3
"""Canonical five-package test and coverage runner shared by CI and release workflows."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

try:
    from scripts.ci_plan import (
        PACKAGE_COVERAGE_TARGETS,
        select_package_tests,
        select_workspace_contract_tests,
    )
except ModuleNotFoundError:
    from ci_plan import (  # type: ignore[no-redef]
        PACKAGE_COVERAGE_TARGETS,
        select_package_tests,
        select_workspace_contract_tests,
    )

CommandRunner = Callable[[Sequence[str], Path, Mapping[str, str]], int]


def resolve_pytest_command(cwd: Path) -> list[str]:
    """Return the pytest executable command, preferring the workspace ``.venv`` binary."""
    for rel in (Path(".venv/bin/pytest"), Path(".venv/Scripts/pytest.exe")):
        candidate = cwd / rel
        if candidate.is_file():
            return [str(candidate)]
    found = shutil.which("pytest")
    if found:
        return [found]
    return [sys.executable, "-m", "pytest"]


def has_built_wheels(wheel_dir: Path) -> bool:
    """Return True when ``wheel_dir`` contains at least one built ``.whl`` file."""
    return wheel_dir.is_dir() and any(wheel_dir.glob("*.whl"))


def select_shard_tests(
    tests: Sequence[str],
    *,
    shard_index: int,
    shard_total: int,
) -> list[str]:
    """Return the deterministic 1-based shard slice of ``tests`` using round-robin striping."""
    if shard_total < 1:
        raise ValueError(f"--shard-total must be >= 1, got {shard_total}")
    if shard_index < 1 or shard_index > shard_total:
        raise ValueError(f"--shard-index must be between 1 and {shard_total}, got {shard_index}")
    return [test for idx, test in enumerate(tests) if idx % shard_total == shard_index - 1]


def build_pytest_command(
    package: str,
    *,
    cwd: Path,
    cov_fail_under: int = 90,
    shard_index: int | None = None,
    shard_total: int | None = None,
    selected_tests: Sequence[str] | None = None,
) -> list[str]:
    """Build the canonical AST-routed pytest command for ``package``."""
    cov_target = PACKAGE_COVERAGE_TARGETS[package]
    tests = (
        list(selected_tests)
        if selected_tests is not None
        else select_package_tests(package, repo_root=cwd)
    )
    if shard_index is not None or shard_total is not None:
        if shard_index is None or shard_total is None:
            raise ValueError("--shard-index and --shard-total must be provided together.")
        tests = select_shard_tests(tests, shard_index=shard_index, shard_total=shard_total)
    return [
        *resolve_pytest_command(cwd),
        "-q",
        f"--cov={cov_target}",
        "--cov-report=xml",
        f"--cov-fail-under={cov_fail_under}",
        "-m",
        "not live",
        "--ignore=tests/live/",
        *tests,
    ]


def build_workspace_contracts_pytest_command(
    *,
    cwd: Path,
    selected_tests: Sequence[str] | None = None,
) -> list[str]:
    """Build the canonical pytest command for shared workspace contract tests."""
    tests = (
        list(selected_tests)
        if selected_tests is not None
        else select_workspace_contract_tests(repo_root=cwd)
    )
    return [
        *resolve_pytest_command(cwd),
        "-q",
        "-m",
        "not live",
        "--ignore=tests/live/",
        *tests,
    ]


def _default_runner(cmd: Sequence[str], cwd: Path, env: Mapping[str, str]) -> int:
    completed = subprocess.run(list(cmd), cwd=cwd, env=dict(env), check=False)
    return int(completed.returncode)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run AST-routed pytest and coverage checks for workspace packages."
    )
    parser.add_argument(
        "package",
        nargs="?",
        default=None,
        help=(
            "Workspace package directory name "
            f"({', '.join(PACKAGE_COVERAGE_TARGETS)}); defaults to $PACKAGE."
        ),
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help=(
            "Run per-package coverage checks sequentially for all workspace packages "
            "followed by shared workspace contract tests."
        ),
    )
    parser.add_argument(
        "--contracts",
        action="store_true",
        help="Run the shared workspace contract test suite once without per-package coverage.",
    )
    parser.add_argument(
        "--wheel-dir",
        type=Path,
        default=Path("dist"),
        help="Directory inspected for built wheels to enable IMEDNET_TEST_WHEELS=1.",
    )
    parser.add_argument(
        "--require-wheels",
        action="store_true",
        help="Fail fast if no built wheels are found in --wheel-dir.",
    )
    parser.add_argument(
        "--cov-fail-under",
        type=int,
        default=90,
        help="Minimum line coverage percentage required for the package (default: 90).",
    )
    parser.add_argument(
        "--shard-index",
        type=int,
        default=None,
        help="1-based shard index when partitioning package tests across parallel CI jobs.",
    )
    parser.add_argument(
        "--shard-total",
        type=int,
        default=None,
        help="Total number of shards when partitioning package tests across parallel CI jobs.",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    cwd: Path | None = None,
    base_env: Mapping[str, str] | None = None,
    runner: CommandRunner | None = None,
) -> int:
    """Execute package-routed pytest and propagate its exact exit status."""
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    work_dir = (cwd or Path.cwd()).resolve()
    env = dict(os.environ if base_env is None else base_env)
    execute = runner or _default_runner

    if args.all and args.contracts:
        print(
            "Cannot combine --all with --contracts.",
            file=sys.stderr,
        )
        return 1

    if args.all or args.contracts:
        flag = "--all" if args.all else "--contracts"
        if args.package is not None:
            print(
                f"Cannot combine {flag} with a specific package argument.",
                file=sys.stderr,
            )
            return 1
        if args.shard_index is not None or args.shard_total is not None:
            print(
                f"Cannot combine {flag} with --shard-index or --shard-total.",
                file=sys.stderr,
            )
            return 1
    else:
        package = (args.package if args.package is not None else env.get("PACKAGE", "")).strip()
        if package not in PACKAGE_COVERAGE_TARGETS:
            valid = ", ".join(PACKAGE_COVERAGE_TARGETS)
            print(
                f"Unexpected test package: {package!r}. Expected one of: {valid}",
                file=sys.stderr,
            )
            return 1

        if (args.shard_index is None) != (args.shard_total is None):
            print(
                "Both --shard-index and --shard-total must be specified together.",
                file=sys.stderr,
            )
            return 1

    wheel_dir = args.wheel_dir if args.wheel_dir.is_absolute() else work_dir / args.wheel_dir
    wheels_present = has_built_wheels(wheel_dir)
    if args.require_wheels and not wheels_present:
        print(f"No built wheels found in {wheel_dir}", file=sys.stderr)
        return 1
    if wheels_present:
        env["IMEDNET_TEST_WHEELS"] = "1"

    if args.contracts:
        contract_tests = select_workspace_contract_tests(repo_root=work_dir)
        if not contract_tests:
            print("No workspace contract tests found.", file=sys.stderr)
            return 1
        cmd = build_workspace_contracts_pytest_command(
            cwd=work_dir,
            selected_tests=contract_tests,
        )
        print(f"==> [workspace-contracts] {' '.join(cmd)}", flush=True)
        return execute(cmd, work_dir, env)

    if args.all:
        for pkg in PACKAGE_COVERAGE_TARGETS:
            selected_tests = select_package_tests(pkg, repo_root=work_dir)
            cmd = build_pytest_command(
                pkg,
                cwd=work_dir,
                cov_fail_under=args.cov_fail_under,
                selected_tests=selected_tests,
            )
            print(f"==> [package-tests:{pkg}] {' '.join(cmd)}", flush=True)
            rc = execute(cmd, work_dir, env)
            if rc != 0:
                return rc
        contract_tests = select_workspace_contract_tests(repo_root=work_dir)
        if contract_tests:
            cmd = build_workspace_contracts_pytest_command(
                cwd=work_dir,
                selected_tests=contract_tests,
            )
            print(f"==> [workspace-contracts] {' '.join(cmd)}", flush=True)
            rc = execute(cmd, work_dir, env)
            if rc != 0:
                return rc
        return 0

    selected_tests = select_package_tests(package, repo_root=work_dir)
    if args.shard_index is not None and args.shard_total is not None:
        try:
            selected_tests = select_shard_tests(
                selected_tests,
                shard_index=args.shard_index,
                shard_total=args.shard_total,
            )
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if not selected_tests:
            print(
                f"Shard {args.shard_index}/{args.shard_total} for {package!r} "
                "has no assigned test files; skipping pytest.",
                flush=True,
            )
            return 0

    cmd = build_pytest_command(
        package,
        cwd=work_dir,
        cov_fail_under=args.cov_fail_under,
        selected_tests=selected_tests,
    )
    return execute(cmd, work_dir, env)


if __name__ == "__main__":
    raise SystemExit(main())
