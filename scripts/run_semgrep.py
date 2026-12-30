#!/usr/bin/env python3
"""Isolated, hash-verified Semgrep static security scanner runner."""

from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REQUIREMENTS_REL = Path(".github/requirements/semgrep-requirements.txt")
DEFAULT_CONFIG_REL = Path(".github/semgrep/security-audit.yml")
DEFAULT_TARGETS: tuple[str, ...] = ("packages", "scripts")
VENV_ROOT_ENV = "IMEDNET_SEMGREP_VENV_DIR"
SYNC_SENTINEL = ".semgrep-requirements.sha256"
REMOTE_CONFIG_PREFIXES: tuple[str, ...] = ("p/", "r/", "s/", "http://", "https://")

CommandRunner = Callable[[Sequence[str], Path], int]


class SemgrepRunnerError(RuntimeError):
    """Raised when Semgrep configuration or environment setup fails."""

    def __init__(self, message: str, *, returncode: int = 1) -> None:
        super().__init__(message)
        self.returncode = returncode


def compute_requirements_digest(requirements_path: Path) -> str:
    """Return the lowercase SHA-256 hex digest of a Semgrep requirements lockfile."""
    return hashlib.sha256(requirements_path.read_bytes()).hexdigest()


def validate_requirements_file(requirements_path: Path) -> None:
    """Verify that the Semgrep requirements lockfile exists and includes SHA-256 hashes."""
    if not requirements_path.is_file():
        raise SemgrepRunnerError(f"Missing Semgrep requirements file: {requirements_path}")

    raw_lines = requirements_path.read_text(encoding="utf-8").splitlines()
    has_requirement = False
    current_pkg: str | None = None
    current_has_hash = False

    for raw_line in raw_lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("--hash=sha256:"):
            if current_pkg is None:
                raise SemgrepRunnerError(
                    f"Orphaned hash entry in {requirements_path}: {stripped!r}"
                )
            current_has_hash = True
            continue
        if stripped.startswith("-"):
            continue

        if current_pkg is not None and not current_has_hash:
            raise SemgrepRunnerError(
                f"Requirement {current_pkg!r} in {requirements_path} is missing --hash=sha256: entries"
            )
        has_requirement = True
        current_pkg = stripped.rstrip("\\").strip()
        current_has_hash = "--hash=sha256:" in stripped

    if current_pkg is not None and not current_has_hash:
        raise SemgrepRunnerError(
            f"Requirement {current_pkg!r} in {requirements_path} is missing --hash=sha256: entries"
        )
    if not has_requirement:
        raise SemgrepRunnerError(f"Semgrep requirements file is empty: {requirements_path}")


def validate_local_config(config_value: str, *, cwd: Path = ROOT) -> Path:
    """Validate that the Semgrep ruleset config points to a local file, not a remote registry."""
    normalized = config_value.strip()
    if not normalized:
        raise SemgrepRunnerError("Semgrep --config path must not be empty.")
    if normalized == "auto" or normalized.startswith(REMOTE_CONFIG_PREFIXES):
        raise SemgrepRunnerError(
            f"Remote or mutable Semgrep config {normalized!r} is forbidden; "
            f"use the vendored local ruleset at {DEFAULT_CONFIG_REL}."
        )
    candidate = Path(normalized)
    resolved = candidate if candidate.is_absolute() else (cwd / candidate)
    if not resolved.is_file():
        raise SemgrepRunnerError(f"Local Semgrep config file not found: {resolved}")
    return resolved


def default_venv_root() -> Path:
    """Return the default cache directory for isolated Semgrep virtual environments."""
    override = os.environ.get(VENV_ROOT_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        base = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
        return base / "imednet-semgrep"
    xdg_cache = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = Path(xdg_cache).expanduser() if xdg_cache else (Path.home() / ".cache")
    return base / "imednet-semgrep"


def resolve_venv_dir(
    requirements_digest: str,
    *,
    venv_root: Path | None = None,
    python_version: tuple[int, int] | None = None,
) -> Path:
    """Return the hash-keyed isolated scanner venv path for a requirements digest."""
    major, minor = python_version or (sys.version_info.major, sys.version_info.minor)
    root = venv_root or default_venv_root()
    return root / f"py{major}.{minor}-{requirements_digest[:16]}"


def _venv_executable(venv_dir: Path, name: str) -> Path:
    if sys.platform == "win32":
        return venv_dir / "Scripts" / f"{name}.exe"
    return venv_dir / "bin" / name


def _default_runner(cmd: Sequence[str], cwd: Path) -> int:
    completed = subprocess.run(list(cmd), cwd=cwd, check=False)
    return int(completed.returncode)


def ensure_semgrep_venv(
    requirements_path: Path,
    *,
    venv_root: Path | None = None,
    python_executable: str = sys.executable,
    cwd: Path = ROOT,
    runner: CommandRunner | None = None,
    force_sync: bool = False,
) -> Path:
    """Create or reuse an isolated, hash-verified Semgrep scanner virtual environment."""
    validate_requirements_file(requirements_path)
    digest = compute_requirements_digest(requirements_path)
    venv_dir = resolve_venv_dir(digest, venv_root=venv_root)

    workspace_venv = (cwd / ".venv").resolve()
    resolved_venv_dir = venv_dir.resolve()
    if resolved_venv_dir == workspace_venv or workspace_venv in resolved_venv_dir.parents:
        raise SemgrepRunnerError(
            f"Isolated Semgrep venv must be stored outside workspace .venv: {resolved_venv_dir}"
        )

    venv_python = _venv_executable(venv_dir, "python")
    venv_semgrep = _venv_executable(venv_dir, "semgrep")
    sentinel = venv_dir / SYNC_SENTINEL

    if (
        not force_sync
        and venv_semgrep.is_file()
        and sentinel.is_file()
        and sentinel.read_text(encoding="utf-8").strip() == digest
    ):
        return venv_semgrep

    execute = runner or _default_runner
    venv_dir.parent.mkdir(parents=True, exist_ok=True)

    if not venv_python.is_file():
        create_cmd = ["uv", "venv", "--python", python_executable, str(venv_dir)]
        rc = execute(create_cmd, cwd)
        if rc != 0:
            raise SemgrepRunnerError(
                f"Failed to create isolated Semgrep venv at {venv_dir} (exit code {rc}).",
                returncode=rc,
            )

    sync_cmd = [
        "uv",
        "pip",
        "sync",
        "--python",
        str(venv_python),
        "--require-hashes",
        str(requirements_path),
    ]
    rc = execute(sync_cmd, cwd)
    if rc != 0:
        if sentinel.exists():
            sentinel.unlink()
        raise SemgrepRunnerError(
            f"Failed to sync Semgrep dependencies with --require-hashes (exit code {rc}).",
            returncode=rc,
        )

    venv_dir.mkdir(parents=True, exist_ok=True)
    sentinel.write_text(f"{digest}\n", encoding="utf-8")
    return venv_semgrep


def build_scan_command(
    semgrep_executable: Path,
    config_path: Path,
    targets: Sequence[str],
) -> list[str]:
    """Build the offline Semgrep scan invocation against a vendored local ruleset."""
    return [
        str(semgrep_executable),
        "scan",
        "--config",
        str(config_path),
        "--metrics",
        "off",
        "--error",
        *targets,
    ]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run Semgrep from an isolated, hash-verified virtual environment "
            "against the vendored local security-audit ruleset."
        )
    )
    parser.add_argument(
        "--requirements",
        type=Path,
        default=DEFAULT_REQUIREMENTS_REL,
        help="Path to the hash-locked Semgrep requirements file.",
    )
    parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG_REL),
        help="Path to the vendored local Semgrep YAML ruleset.",
    )
    parser.add_argument(
        "--venv-root",
        type=Path,
        default=None,
        help=(
            "Optional directory for hash-keyed isolated Semgrep virtual environments "
            f"(defaults to ${VENV_ROOT_ENV} or OS cache directory)."
        ),
    )
    parser.add_argument(
        "--force-sync",
        action="store_true",
        help="Re-run uv pip sync --require-hashes even if the cached venv digest matches.",
    )
    parser.add_argument(
        "targets",
        nargs="*",
        help="Target directories or files to scan (defaults to packages scripts).",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: CommandRunner | None = None,
    cwd: Path | None = None,
    python_executable: str = sys.executable,
) -> int:
    """Sync the isolated Semgrep venv and scan target paths against local rules."""
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    work_dir = cwd or ROOT
    execute = runner or _default_runner

    req_path = args.requirements
    if not req_path.is_absolute():
        req_path = work_dir / req_path

    try:
        config_path = validate_local_config(args.config, cwd=work_dir)
        semgrep_exe = ensure_semgrep_venv(
            req_path,
            venv_root=args.venv_root,
            python_executable=python_executable,
            cwd=work_dir,
            runner=execute,
            force_sync=args.force_sync,
        )
    except (OSError, SemgrepRunnerError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return exc.returncode if isinstance(exc, SemgrepRunnerError) else 1

    targets = tuple(args.targets) if args.targets else DEFAULT_TARGETS
    scan_cmd = build_scan_command(semgrep_exe, config_path, targets)
    return execute(scan_cmd, work_dir)


if __name__ == "__main__":
    raise SystemExit(main())
