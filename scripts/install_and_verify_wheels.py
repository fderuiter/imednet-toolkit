#!/usr/bin/env python3
"""Install built workspace wheels and verify imports resolve to site-packages."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

PACKAGE_DISTRIBUTIONS: dict[str, tuple[str, str]] = {
    "core": ("imednet", "imednet"),
    "plugins-workflows": ("imednet_workflows", "imednet_workflows"),
    "providers-airflow": (
        "apache_airflow_providers_imednet",
        "apache_airflow_providers_imednet",
    ),
    "plugins-sinks": ("imednet_plugins_sinks", "imednet_sinks"),
    "plugins-tui": ("imednet_tui", "imednet_tui"),
}


def resolve_expected_wheels(
    wheel_dir: Path,
    build_matrix: Sequence[str],
) -> list[Path]:
    """Validate that every package in ``build_matrix`` has a built wheel in ``wheel_dir``."""
    if not build_matrix:
        raise ValueError("build_matrix must be non-empty when verifying built wheels")
    if not wheel_dir.is_dir():
        raise FileNotFoundError(f"Wheel directory does not exist: {wheel_dir}")

    all_wheels = sorted(wheel_dir.glob("*.whl"))
    if not all_wheels:
        raise FileNotFoundError(f"No built .whl files found in {wheel_dir}")

    matched: list[Path] = []
    missing: list[str] = []
    for package in build_matrix:
        if package not in PACKAGE_DISTRIBUTIONS:
            raise ValueError(f"Unknown workspace package in build_matrix: {package}")
        dist_prefix, _ = PACKAGE_DISTRIBUTIONS[package]
        pkg_wheels = [w for w in all_wheels if w.name.startswith(f"{dist_prefix}-")]
        if not pkg_wheels:
            missing.append(f"{package} ({dist_prefix}-*.whl)")
        else:
            matched.extend(pkg_wheels)

    if missing:
        found_names = ", ".join(w.name for w in all_wheels)
        raise FileNotFoundError(
            f"Missing expected built wheel(s) for build_matrix: {', '.join(missing)}. "
            f"Found in {wheel_dir}: {found_names}"
        )

    # Deduplicate while preserving sorted order
    return sorted(dict.fromkeys(matched))


def verify_module_import_origin(
    module_name: str,
    *,
    python_executable: str | None = None,
    repo_root: Path | None = None,
) -> Path:
    """Verify ``module_name`` imports from installed site-packages, not the editable source tree."""
    exe = python_executable or sys.executable
    root = (repo_root or Path(__file__).resolve().parents[1]).resolve()
    packages_dir = (root / "packages").resolve()

    probe = (
        "import importlib, pathlib, sysconfig; "
        f"mod = importlib.import_module({module_name!r}); "
        "mod_file = getattr(mod, '__file__', None); "
        "assert mod_file, f'Module {mod.__name__} has no __file__'; "
        "resolved = pathlib.Path(mod_file).resolve(); "
        "paths = sysconfig.get_paths(); "
        "print(resolved); "
        "print(pathlib.Path(paths['purelib']).resolve()); "
        "print(pathlib.Path(paths['platlib']).resolve())"
    )
    proc = subprocess.run(
        [exe, "-c", probe],
        cwd=tempfile.gettempdir(),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Failed to import installed module '{module_name}':\n"
            f"{proc.stdout}\n{proc.stderr}".strip()
        )

    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if len(lines) < 3:
        raise RuntimeError(f"Unexpected import probe output for '{module_name}': {proc.stdout!r}")

    resolved_path = Path(lines[-3]).resolve()
    purelib = Path(lines[-2]).resolve()
    platlib = Path(lines[-1]).resolve()

    if resolved_path.is_relative_to(packages_dir):
        raise RuntimeError(
            f"Module '{module_name}' resolved to editable source tree ({resolved_path}) "
            f"instead of installed site-packages ({purelib})."
        )
    if not (resolved_path.is_relative_to(purelib) or resolved_path.is_relative_to(platlib)):
        raise RuntimeError(
            f"Module '{module_name}' resolved outside site-packages: {resolved_path} "
            f"(expected under {purelib} or {platlib})."
        )
    return resolved_path


def install_and_verify(
    *,
    wheel_dir: Path,
    build_matrix: Sequence[str],
    target_package: str | None = None,
    python_executable: str | None = None,
    repo_root: Path | None = None,
) -> list[Path]:
    """Resolve, install, and verify built workspace wheels."""
    exe = python_executable or sys.executable
    wheels = resolve_expected_wheels(wheel_dir, build_matrix)

    install_cmd = [
        "uv",
        "pip",
        "install",
        "--python",
        exe,
        "--force-reinstall",
        "--no-cache",
        "--no-deps",
        *(str(w) for w in wheels),
    ]
    result = subprocess.run(install_cmd, check=False)
    if result.returncode != 0:
        raise RuntimeError(
            f"uv pip install failed with exit code {result.returncode}: {' '.join(install_cmd)}"
        )

    packages_to_verify: list[str] = []
    if target_package is not None:
        if target_package not in PACKAGE_DISTRIBUTIONS:
            raise ValueError(f"Unknown target package: {target_package}")
        if target_package in build_matrix:
            packages_to_verify.append(target_package)
        if "core" in build_matrix and "core" not in packages_to_verify:
            packages_to_verify.append("core")
    if not packages_to_verify:
        packages_to_verify = list(build_matrix)

    verified_paths: list[Path] = []
    for pkg in packages_to_verify:
        _, module_name = PACKAGE_DISTRIBUTIONS[pkg]
        origin = verify_module_import_origin(
            module_name,
            python_executable=exe,
            repo_root=repo_root,
        )
        print(f"Verified installed distribution import: {module_name} -> {origin}")
        verified_paths.append(origin)
    return verified_paths


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Install expected built workspace wheels and prove imports resolve to site-packages."
    )
    parser.add_argument(
        "--wheel-dir",
        type=Path,
        required=True,
        help="Directory containing downloaded .whl artifacts.",
    )
    parser.add_argument(
        "--build-matrix",
        required=True,
        help="JSON array of workspace package directory names expected in wheel-dir.",
    )
    parser.add_argument(
        "--target-package",
        default=None,
        help="Optional target package being tested (verifies it and core when in build-matrix).",
    )
    args = parser.parse_args(argv)

    try:
        parsed_matrix = json.loads(args.build_matrix)
        if not isinstance(parsed_matrix, list) or not all(
            isinstance(item, str) for item in parsed_matrix
        ):
            raise ValueError("--build-matrix must be a JSON list of package names")
        install_and_verify(
            wheel_dir=args.wheel_dir,
            build_matrix=parsed_matrix,
            target_package=args.target_package,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
