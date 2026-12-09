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
    from scripts.ci_plan import PACKAGE_COVERAGE_TARGETS, select_package_tests
except ModuleNotFoundError:
    from ci_plan import PACKAGE_COVERAGE_TARGETS, select_package_tests  # type: ignore[no-redef]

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


def build_pytest_command(
    package: str,
    *,
    cwd: Path,
    cov_fail_under: int = 90,
) -> list[str]:
    """Build the canonical AST-routed pytest command for ``package``."""
    cov_target = PACKAGE_COVERAGE_TARGETS[package]
    selected_tests = select_package_tests(package, repo_root=cwd)
    return [
        *resolve_pytest_command(cwd),
        "-q",
        f"--cov={cov_target}",
        "--cov-report=xml",
        f"--cov-fail-under={cov_fail_under}",
        "-m",
        "not live",
        "--ignore=tests/live/",
        *selected_tests,
    ]


def _default_runner(cmd: Sequence[str], cwd: Path, env: Mapping[str, str]) -> int:
    completed = subprocess.run(list(cmd), cwd=cwd, env=dict(env), check=False)
    return int(completed.returncode)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run AST-routed pytest and coverage checks for a single workspace package."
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

    package = (args.package if args.package is not None else env.get("PACKAGE", "")).strip()
    if package not in PACKAGE_COVERAGE_TARGETS:
        valid = ", ".join(PACKAGE_COVERAGE_TARGETS)
        print(
            f"Unexpected test package: {package!r}. Expected one of: {valid}",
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

    cmd = build_pytest_command(package, cwd=work_dir, cov_fail_under=args.cov_fail_under)
    return execute(cmd, work_dir, env)


if __name__ == "__main__":
    raise SystemExit(main())
