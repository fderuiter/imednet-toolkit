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
REQUIRED_TOOL_PINS = ("pre-commit", "pip-audit", "semgrep", "vulture", "pylint", "zizmor")

CommandRunner = Callable[[Sequence[str], Path], int]


class QualityGateConfigError(RuntimeError):
    """Raised when canonical tool pins cannot be resolved from pyproject.toml."""


def load_tool_pins(pyproject_path: Path = ROOT / "pyproject.toml") -> dict[str, str]:
    """Load canonical pinned verification tool versions from ``[tool.imednet.quality-pins]``."""
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    quality_pins = data.get("tool", {}).get("imednet", {}).get("quality-pins")
    if not isinstance(quality_pins, Mapping):
        raise QualityGateConfigError("Missing [tool.imednet.quality-pins] table in pyproject.toml")

    pins: dict[str, str] = {}
    for tool_name in REQUIRED_TOOL_PINS:
        raw_version = quality_pins.get(tool_name)
        if not isinstance(raw_version, str) or not raw_version.strip():
            raise QualityGateConfigError(
                f"Missing pinned version for '{tool_name}' in [tool.imednet.quality-pins]"
            )
        pins[tool_name] = raw_version.strip()
    return pins


def build_commands(
    pins: Mapping[str, str],
    *,
    with_pre_commit: bool = False,
    python_executable: str = sys.executable,
) -> list[tuple[str, list[str]]]:
    """Build the ordered list of ``(label, argv)`` quality gate commands."""
    commands: list[tuple[str, list[str]]] = []
    if with_pre_commit:
        commands.append(
            (
                "pre-commit",
                [
                    "uvx",
                    "--from",
                    f"pre-commit=={pins['pre-commit']}",
                    "pre-commit",
                    "run",
                    "--all-files",
                    "--show-diff-on-failure",
                ],
            )
        )

    commands.extend(
        [
            (
                "ruff-baseline-ratchet",
                [
                    python_executable,
                    "scripts/check_ruff_baseline.py",
                ],
            ),
            (
                "audit-dependencies",
                [
                    python_executable,
                    "scripts/audit_dependencies.py",
                    "--pip-audit-spec",
                    f"pip-audit=={pins['pip-audit']}",
                ],
            ),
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
                    "uvx",
                    "--from",
                    f"zizmor=={pins['zizmor']}",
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
                    "uvx",
                    "--from",
                    f"vulture=={pins['vulture']}",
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
                    "uvx",
                    "--from",
                    f"pylint=={pins['pylint']}",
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

    commands = build_commands(pins, with_pre_commit=args.with_pre_commit)
    for label, cmd in commands:
        print(f"==> [{label}] {' '.join(cmd)}", flush=True)
        rc = execute(cmd, work_dir)
        if rc != 0:
            print(f"Quality gate '{label}' failed with exit code {rc}.", file=sys.stderr)
            return rc

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
