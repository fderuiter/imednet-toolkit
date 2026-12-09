#!/usr/bin/env python3
"""Canonical five-package test and coverage runner shared by CI and release workflows."""

from __future__ import annotations

import argparse
import glob
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

CommandRunner = Callable[[Sequence[str], Path, Mapping[str, str]], int]


@dataclass(frozen=True)
class PackageTestSpec:
    """Pytest target routing and coverage module for a workspace package."""

    cov_target: str
    test_args: tuple[str, ...]


PACKAGE_TEST_SPECS: dict[str, PackageTestSpec] = {
    "core": PackageTestSpec(
        cov_target="imednet",
        test_args=(
            "--ignore-glob=*airflow*",
            "--ignore-glob=*workflows*",
            "--ignore-glob=*tui/*",
            "tests/",
        ),
    ),
    "plugins-workflows": PackageTestSpec(
        cov_target="imednet_workflows",
        test_args=(
            "tests/unit/test_workflows*.py",
            "tests/integration/test_workflows*.py",
            "tests/integration/test_sync_worker_integration.py",
            "tests/unit/workflows/",
            "tests/workflows/",
            "tests/unit/test_chunked_pipeline.py",
            "tests/unit/cli/",
            "tests/unit/test_config_version_control.py",
            "tests/unit/test_duckdb_ingestion_workflow.py",
            "tests/unit/test_job_poller.py",
            "tests/unit/test_record_mapper.py",
            "tests/unit/test_record_mapper_hierarchy.py",
            "tests/unit/test_state_ledger.py",
            "tests/unit/test_state_ledger_providers.py",
            "tests/unit/test_study_structure.py",
            "tests/unit/test_sync_worker.py",
            "tests/unit/test_cached_records_loader.py",
            "tests/unit/test_batch_validation_and_polling.py",
            "tests/unit/test_keyed_upserts_and_watermark_recovery.py",
            "tests/unit/test_mode_safe_plugin_protocols.py",
            "tests/unit/test_tabular_import.py",
            "tests/unit/test_airflow_cas_and_wildcards.py",
            "tests/unit/test_idempotent_syncs_and_sdtm_lineage.py",
            "tests/unit/test_scoped_sdtm_enrichment_standards_contracts.py",
            "tests/unit/test_sink_phi_resolution_unification.py",
            "tests/unit/test_spi_streaming_checkpoints.py",
        ),
    ),
    "providers-airflow": PackageTestSpec(
        cov_target="apache_airflow_providers_imednet",
        test_args=(
            "tests/unit/test_airflow*.py",
            "tests/integration/test_airflow*.py",
        ),
    ),
    "plugins-sinks": PackageTestSpec(
        cov_target="imednet_sinks",
        test_args=("packages/plugins-sinks/tests/",),
    ),
    "plugins-tui": PackageTestSpec(
        cov_target="imednet_tui",
        test_args=(
            "packages/plugins-tui/tests/",
            "tests/unit/tui/",
            "tests/unit/cli/test_tui_cli.py",
        ),
    ),
}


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


def expand_test_args(test_args: Sequence[str], cwd: Path) -> list[str]:
    """Expand positional glob patterns relative to ``cwd`` while leaving options untouched."""
    expanded: list[str] = []
    for arg in test_args:
        if not arg.startswith("-") and any(ch in arg for ch in "*?["):
            matches = sorted(glob.glob(arg, root_dir=cwd))
            if matches:
                expanded.extend(matches)
            else:
                expanded.append(arg)
        else:
            expanded.append(arg)
    return expanded


def has_built_wheels(wheel_dir: Path) -> bool:
    """Return True when ``wheel_dir`` contains at least one built ``.whl`` file."""
    return wheel_dir.is_dir() and any(wheel_dir.glob("*.whl"))


def build_pytest_command(
    package: str,
    *,
    cwd: Path,
    cov_fail_under: int = 90,
) -> list[str]:
    """Build the canonical pytest command for ``package``."""
    spec = PACKAGE_TEST_SPECS[package]
    return [
        *resolve_pytest_command(cwd),
        "-q",
        f"--cov={spec.cov_target}",
        "--cov-report=xml",
        f"--cov-fail-under={cov_fail_under}",
        "-m",
        "not live",
        "--ignore=tests/live/",
        *expand_test_args(spec.test_args, cwd),
    ]


def _default_runner(cmd: Sequence[str], cwd: Path, env: Mapping[str, str]) -> int:
    completed = subprocess.run(list(cmd), cwd=cwd, env=dict(env), check=False)
    return int(completed.returncode)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run routed pytest and coverage checks for a single workspace package."
    )
    parser.add_argument(
        "package",
        nargs="?",
        default=None,
        help=(
            "Workspace package directory name "
            f"({', '.join(PACKAGE_TEST_SPECS)}); defaults to $PACKAGE."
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
    if package not in PACKAGE_TEST_SPECS:
        valid = ", ".join(PACKAGE_TEST_SPECS)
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
