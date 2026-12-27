#!/usr/bin/env python3
"""Canonical workspace quality, security, typing, and model-stub verification runner."""

from __future__ import annotations

import argparse
import subprocess
import sys
import tomllib
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SEMGREP_REQUIREMENTS_REL = Path(".github/requirements/semgrep-requirements.txt")
TOOL_DEPENDENCY_GROUPS: Mapping[str, tuple[str, str]] = {
    "pre-commit": ("pre-commit", "pre-commit"),
    "pip-audit": ("audit", "pip-audit"),
    "vulture": ("vulture", "vulture"),
    "pylint": ("pylint", "pylint"),
    "zizmor": ("zizmor", "zizmor"),
}
REQUIRED_TOOL_PINS = ("pre-commit", "pip-audit", "semgrep", "vulture", "pylint", "zizmor")

CommandRunner = Callable[[Sequence[str], Path], int]


class QualityGateConfigError(RuntimeError):
    """Raised when canonical tool pins cannot be resolved from pyproject.toml or requirements."""


def _parse_exact_pin(requirements: Sequence[object], package_name: str, source_label: str) -> str:
    """Extract an exact ``package==version`` pin from a list of requirement strings."""
    prefix = f"{package_name}=="
    for entry in requirements:
        if isinstance(entry, str):
            cleaned = entry.split("#", 1)[0].strip()
            if cleaned.startswith(prefix):
                version = cleaned[len(prefix) :].strip()
                if version:
                    return version
    raise QualityGateConfigError(f"Missing pinned version for '{package_name}' in {source_label}")


def load_tool_pins(
    pyproject_path: Path = ROOT / "pyproject.toml",
    semgrep_requirements_path: Path | None = None,
) -> dict[str, str]:
    """Load canonical pinned verification tool versions from dependency-groups and semgrep reqs."""
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    dep_groups = data.get("dependency-groups")
    if not isinstance(dep_groups, Mapping):
        raise QualityGateConfigError("Missing [dependency-groups] table in pyproject.toml")

    pins: dict[str, str] = {}
    for tool_name, (group_name, package_name) in TOOL_DEPENDENCY_GROUPS.items():
        group_entries = dep_groups.get(group_name)
        if not isinstance(group_entries, list):
            raise QualityGateConfigError(
                f"Missing [dependency-groups].{group_name} list in pyproject.toml"
            )
        pins[tool_name] = _parse_exact_pin(
            group_entries,
            package_name,
            f"[dependency-groups].{group_name}",
        )

    semgrep_path = semgrep_requirements_path or (pyproject_path.parent / SEMGREP_REQUIREMENTS_REL)
    if not semgrep_path.is_file():
        raise QualityGateConfigError(f"Missing semgrep requirements file: {semgrep_path}")
    semgrep_lines = semgrep_path.read_text(encoding="utf-8").splitlines()
    pins["semgrep"] = _parse_exact_pin(semgrep_lines, "semgrep", str(semgrep_path))
    return pins


def build_commands(
    pins: Mapping[str, str],
    *,
    with_pre_commit: bool = False,
    skip_dependency_audit: bool = False,
    python_executable: str = sys.executable,
) -> list[tuple[str, list[str]]]:
    """Build the ordered list of ``(label, argv)`` quality gate commands."""
    commands: list[tuple[str, list[str]]] = []
    if with_pre_commit:
        commands.append(
            (
                "pre-commit",
                [
                    "uv",
                    "run",
                    "--locked",
                    "--inexact",
                    "--only-group",
                    "pre-commit",
                    "pre-commit",
                    "run",
                    "--all-files",
                    "--show-diff-on-failure",
                ],
            )
        )

    commands.append(
        (
            "ruff-baseline-ratchet",
            [
                python_executable,
                "scripts/check_ruff_baseline.py",
            ],
        )
    )
    if not skip_dependency_audit:
        commands.append(
            (
                "audit-dependencies",
                [
                    python_executable,
                    "scripts/audit_dependencies.py",
                ],
            )
        )

    commands.extend(
        [
            (
                "semgrep",
                [
                    "uvx",
                    "--from",
                    f"semgrep=={pins['semgrep']}",
                    "semgrep",
                    "scan",
                    "--config",
                    "p/security-audit",
                    "--metrics",
                    "off",
                    "--error",
                    "packages",
                    "scripts",
                ],
            ),
            (
                "zizmor",
                [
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
                ],
            ),
            (
                "vulture",
                [
                    "uv",
                    "run",
                    "--locked",
                    "--inexact",
                    "--only-group",
                    "vulture",
                    "vulture",
                    "packages",
                    "vulture_whitelist.py",
                    "--min-confidence",
                    "80",
                    "--exclude",
                    "**/tests/**,**/docs/**,**/scripts/**",
                ],
            ),
            (
                "pylint-duplicate-code",
                [
                    "uv",
                    "run",
                    "--locked",
                    "--inexact",
                    "--only-group",
                    "pylint",
                    "pylint",
                    "--rcfile=pyproject.toml",
                    "--disable=all",
                    "--enable=duplicate-code",
                    "packages",
                ],
            ),
            (
                "mypy",
                [
                    python_executable,
                    "-m",
                    "mypy",
                    "packages",
                    "examples",
                    "tests/typing/endpoint_contracts.py",
                    "scripts",
                ],
            ),
            (
                "model-stubs-check",
                [python_executable, "-m", "imednet.models.engine", "--check"],
            ),
            (
                "model-stubs-typecheck",
                [python_executable, "-m", "imednet.models.engine", "--typecheck"],
            ),
        ]
    )
    return commands


def _default_runner(cmd: Sequence[str], cwd: Path) -> int:
    completed = subprocess.run(list(cmd), cwd=cwd, check=False)
    return int(completed.returncode)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run canonical workspace quality, security, typing, and model-stub gates "
            "using tool pins from pyproject.toml."
        )
    )
    parser.add_argument(
        "--with-pre-commit",
        action="store_true",
        help="Run pre-commit hooks across all files before the quality gates.",
    )
    parser.add_argument(
        "--skip-dependency-audit",
        action="store_true",
        help=(
            "Skip scripts/audit_dependencies.py (intended for scheduled assurance runs "
            "covered by the dedicated dependency-audit workflow)."
        ),
    )
    parser.add_argument(
        "--pyproject",
        type=Path,
        default=ROOT / "pyproject.toml",
        help="Path to the root pyproject.toml containing canonical tool pins.",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: CommandRunner | None = None,
    cwd: Path | None = None,
) -> int:
    """Run all configured workspace quality gates, failing fast on any error."""
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    work_dir = cwd or ROOT
    execute = runner or _default_runner

    try:
        pins = load_tool_pins(args.pyproject)
    except (OSError, tomllib.TOMLDecodeError, QualityGateConfigError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    commands = build_commands(
        pins,
        with_pre_commit=args.with_pre_commit,
        skip_dependency_audit=args.skip_dependency_audit,
    )
    for label, cmd in commands:
        print(f"==> [{label}] {' '.join(cmd)}", flush=True)
        rc = execute(cmd, work_dir)
        if rc != 0:
            print(f"Quality gate '{label}' failed with exit code {rc}.", file=sys.stderr)
            return rc

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
