#!/usr/bin/env python3
"""Canonical fast README, root-file, release-notes, and docs hygiene runner."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import traceback
from collections.abc import Callable, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

CommandRunner = Callable[[Sequence[str], Path], int]
DocsCheck = tuple[str, Callable[[], bool]]
QuickStartRunner = Callable[[Path], int]

HYGIENE_SCRIPTS: tuple[tuple[str, str], ...] = (
    ("lint-readme", "scripts/lint_readme.py"),
    ("check-root-files", "scripts/check_root_files.py"),
    ("validate-release-notes", "scripts/validate_release_notes.py"),
)

VALIDATE_DOCS_CHECKS: tuple[str, ...] = (
    "check_documented_extras",
    "check_packages_registered",
    "check_readme_github_pages_routes",
    "check_pypi_install_tags",
    "check_cli_snippets",
)

_QUICKSTART_CODE_BLOCK_RE = re.compile(r"```python\n(.*?)\n```", re.DOTALL)


def build_script_commands(
    *,
    python_executable: str = sys.executable,
) -> list[tuple[str, list[str]]]:
    """Build the ordered list of ``(label, argv)`` fast hygiene script commands."""
    return [(label, [python_executable, script_path]) for label, script_path in HYGIENE_SCRIPTS]


def _default_runner(cmd: Sequence[str], cwd: Path) -> int:
    completed = subprocess.run(list(cmd), cwd=cwd, check=False)
    return int(completed.returncode)


def build_validate_docs_checks(repo_root: Path = ROOT) -> list[DocsCheck]:
    """Load the five fast ``scripts.validate_docs`` checks bound to ``repo_root``."""
    root_str = str(ROOT)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)

    import scripts.validate_docs as vd

    def _make_check(fn: Callable[..., object], root: Path) -> Callable[[], bool]:
        def _run() -> bool:
            return bool(fn(repo_root=root))

        return _run

    checks: list[DocsCheck] = []
    for check_name in VALIDATE_DOCS_CHECKS:
        check_fn: Callable[..., object] = getattr(vd, check_name)
        checks.append((check_name, _make_check(check_fn, repo_root)))
    return checks


def run_validate_docs_checks(
    repo_root: Path = ROOT,
    *,
    checks: Sequence[DocsCheck] | None = None,
) -> int:
    """Run the fast ``scripts.validate_docs`` checks in sequence, failing fast on error."""
    resolved_checks = list(checks) if checks is not None else build_validate_docs_checks(repo_root)
    for check_name, check_fn in resolved_checks:
        print(f"==> [validate-docs:{check_name}]", flush=True)
        if check_fn():
            print(f"Fast hygiene check 'validate-docs:{check_name}' failed.", file=sys.stderr)
            return 1
    return 0


def extract_readme_quickstart_snippet(readme_path: Path) -> str:
    """Extract the ``README.md`` Quick Start Python block and enforce ``simulation_mode=True``."""
    text = readme_path.read_text(encoding="utf-8")
    match = _QUICKSTART_CODE_BLOCK_RE.search(text)
    if match is None:
        raise ValueError(f"Quick Start python snippet not found in {readme_path.name}")
    snippet = match.group(1)
    if "simulation_mode=True" not in snippet:
        raise ValueError("Quick Start snippet must use simulation_mode=True")
    return snippet


def run_readme_quickstart(readme_path: Path = ROOT / "README.md") -> int:
    """Extract and execute the ``README.md`` Quick Start snippet in simulation mode."""
    print(f"==> [readme-quickstart] {readme_path.name}", flush=True)
    try:
        snippet = extract_readme_quickstart_snippet(readme_path)
    except (OSError, ValueError) as exc:
        print(f"Fast hygiene check 'readme-quickstart' failed: {exc}", file=sys.stderr)
        return 1

    try:
        # nosemgrep: python.lang.security.audit.exec-detected.exec-detected  # Executes trusted repo README.md Quick Start snippet verified to use simulation_mode=True
        exec(compile(snippet, str(readme_path), "exec"), {})  # noqa: S102
    except Exception:
        traceback.print_exc(file=sys.stderr)
        print("Fast hygiene check 'readme-quickstart' failed during execution.", file=sys.stderr)
        return 1

    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run canonical fast README, root-file, release-notes, validate_docs, "
            "and README Quick Start hygiene checks."
        )
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=ROOT,
        help="Path to the repository root directory.",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: CommandRunner | None = None,
    docs_checks: Sequence[DocsCheck] | None = None,
    quickstart_runner: QuickStartRunner | None = None,
    cwd: Path | None = None,
) -> int:
    """Run all configured fast hygiene checks, failing fast on any error."""
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    work_dir = cwd or args.repo_root
    execute = runner or _default_runner
    run_quickstart = quickstart_runner or run_readme_quickstart

    for label, cmd in build_script_commands():
        print(f"==> [{label}] {' '.join(cmd)}", flush=True)
        rc = execute(cmd, work_dir)
        if rc != 0:
            print(f"Fast hygiene check '{label}' failed with exit code {rc}.", file=sys.stderr)
            return rc

    docs_rc = run_validate_docs_checks(work_dir, checks=docs_checks)
    if docs_rc != 0:
        return docs_rc

    quickstart_rc = run_quickstart(work_dir / "README.md")
    if quickstart_rc != 0:
        return quickstart_rc

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
