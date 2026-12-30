#!/usr/bin/env python3
"""Audit every external package in uv.lock via PEP 751 pylock.toml and pip-audit."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TIMEOUT_SECONDS = 60
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_RETRY_BACKOFF_SECONDS = 2.0
LOCAL_SOURCE_KEYS = frozenset({"editable", "virtual", "directory", "path"})
FALSY_ENV_VALUES = frozenset({"", "0", "false", "no"})
LOCKED_AUDIT_CMD_PREFIX: tuple[str, ...] = (
    "uv",
    "run",
    "--locked",
    "--inexact",
    "--only-group",
    "audit",
    "pip-audit",
)

CommandRunner = Callable[[list[str], Path, Mapping[str, str]], subprocess.CompletedProcess[str]]
SleepFn = Callable[[float], None]

_NON_TRANSIENT_STDERR_PATTERN = re.compile(
    r"(?:usage:|unrecognized\s+arguments|error:\s+argument|invalid\s+choice|"
    r"\b4(?:0\d|1\d|2[0-8]|3\d|5\d)\s+client\s+error\b|"
    r"\b(?:http(?:\s+status|\s+error)?|status(?:\s+code)?)\s*[:=]?\s*"
    r"4(?:0\d|1\d|2[0-8]|3\d|5\d)\b)",
    re.IGNORECASE,
)
_TRANSIENT_OSV_STDERR_PATTERN = re.compile(
    r"(?:\b5\d{2}\s+(?:server\s+error|bad\s+gateway|service\s+unavailable|"
    r"gateway\s+time-?out|internal\s+server\s+error)\b|"
    r"\b(?:http(?:\s+status|\s+error)?|status(?:\s+code)?)\s*[:=]?\s*(?:429|5\d{2})\b|"
    r"\b429\s+(?:client\s+error|too\s+many\s+requests)\b|"
    r"\btoo\s+many\s+requests\b|"
    r"\b(?:bad\s+gateway|service\s+unavailable|gateway\s+time-?out|"
    r"internal\s+server\s+error)\b|"
    r"\b(?:connectionerror|connectionreseterror|connectionabortederror|"
    r"connectionrefusederror|remotedisconnected|readtimeout|connecttimeout|"
    r"timeouterror|readtimeouterror|connecttimeouterror|maxretryerror|"
    r"protocolerror|chunkedencodingerror|sslerror|ssleoferror)\b|"
    r"(?<!-)\b(?:timeout|network\s+timeout|timed\s+out|connection\s+reset|"
    r"connection\s+timed\s+out|connection\s+aborted|"
    r"temporary\s+failure\s+in\s+name\s+resolution|"
    r"failed\s+to\s+establish\s+a\s+new\s+connection|"
    r"name\s+or\s+service\s+not\s+known)\b)",
    re.IGNORECASE,
)


class AuditDependencyError(RuntimeError):
    """Raised when lockfile verification, export, or audit coverage validation fails."""


def load_default_pip_audit_spec(repo_root: Path = ROOT) -> str:
    """Resolve the pinned ``pip-audit==...`` spec from ``[dependency-groups].audit``."""
    pyproject_path = repo_root / "pyproject.toml"
    if not pyproject_path.is_file():
        pyproject_path = ROOT / "pyproject.toml"
    try:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise AuditDependencyError(f"Unable to parse {pyproject_path}: {exc}") from exc

    dep_groups = data.get("dependency-groups")
    audit_deps = dep_groups.get("audit") if isinstance(dep_groups, Mapping) else None
    if isinstance(audit_deps, list):
        for entry in audit_deps:
            if isinstance(entry, str):
                cleaned = entry.strip()
                if cleaned.startswith("pip-audit==") and len(cleaned) > len("pip-audit=="):
                    return cleaned
    raise AuditDependencyError(
        f"Missing pinned 'pip-audit==<version>' entry in [dependency-groups].audit ({pyproject_path})"
    )


def normalize_package_name(name: str) -> str:
    """Normalize a Python distribution name according to PEP 503.

    Args:
        name: Raw package distribution name.

    Returns:
        Lowercase distribution name with runs of ``-``, ``_``, and ``.`` collapsed to ``-``.
    """
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def _default_runner(
    cmd: list[str],
    cwd: Path,
    env: Mapping[str, str],
) -> subprocess.CompletedProcess[str]:
    """Execute a subprocess command and capture UTF-8 standard streams.

    Args:
        cmd: Argument vector to execute.
        cwd: Working directory for the child process.
        env: Environment variable mapping for the child process.

    Returns:
        Completed subprocess result with decoded ``stdout`` and ``stderr``.

    Raises:
        AuditDependencyError: If the executable cannot be launched.
    """
    try:
        return subprocess.run(
            cmd,
            cwd=cwd,
            env=dict(env),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        raise AuditDependencyError(f"Failed executing {cmd[0]}: {exc}") from exc


def collect_locked_external_packages(lock_path: Path) -> set[tuple[str, str]]:
    """Extract all external ``(normalized_name, version)`` pairs from ``uv.lock``.

    Args:
        lock_path: Path to the workspace ``uv.lock`` file.

    Returns:
        Set of ``(normalized_name, version)`` tuples for all non-workspace packages.

    Raises:
        AuditDependencyError: If ``uv.lock`` is missing, malformed, or omits an external version.
    """
    if not lock_path.is_file():
        raise AuditDependencyError(f"Lockfile not found: {lock_path}")

    try:
        lock_data = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise AuditDependencyError(f"Unable to parse {lock_path}: {exc}") from exc

    raw_packages = lock_data.get("package")
    if not isinstance(raw_packages, list) or not raw_packages:
        raise AuditDependencyError(f"No [[package]] entries found in {lock_path}")

    external_packages: set[tuple[str, str]] = set()
    for idx, pkg in enumerate(raw_packages):
        if not isinstance(pkg, dict):
            raise AuditDependencyError(f"Malformed [[package]] entry #{idx} in {lock_path}")

        raw_name = pkg.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise AuditDependencyError(f"Missing package name at entry #{idx} in {lock_path}")

        source = pkg.get("source")
        if isinstance(source, dict) and any(key in source for key in LOCAL_SOURCE_KEYS):
            continue

        raw_version = pkg.get("version")
        if not isinstance(raw_version, str) or not raw_version.strip():
            raise AuditDependencyError(
                f"External package '{raw_name}' in {lock_path} has no pinned version."
            )

        external_packages.add((normalize_package_name(raw_name), raw_version.strip()))

    if not external_packages:
        raise AuditDependencyError(f"No external packages discovered in {lock_path}")

    return external_packages


def _format_vulnerability(name: str, version: str, vuln: Mapping[str, object]) -> str:
    """Format a single vulnerability entry for human-readable failure output.

    Args:
        name: Audited package name.
        version: Audited package version.
        vuln: Vulnerability mapping from ``pip-audit`` JSON output.

    Returns:
        Formatted single-line diagnostic summary.
    """
    vuln_id = str(vuln.get("id") or "UNKNOWN")
    raw_aliases = vuln.get("aliases")
    aliases = (
        [str(alias) for alias in raw_aliases if alias] if isinstance(raw_aliases, list) else []
    )
    raw_fixes = vuln.get("fix_versions")
    fixes = [str(fix) for fix in raw_fixes if fix] if isinstance(raw_fixes, list) else []
    alias_suffix = f" (aliases: {', '.join(aliases)})" if aliases else ""
    fix_suffix = f" [fix: {', '.join(fixes)}]" if fixes else " [fix: none listed]"
    return f"{name}=={version}: {vuln_id}{alias_suffix}{fix_suffix}"


def verify_audit_report(
    report_json: str,
    expected_packages: set[tuple[str, str]],
) -> list[str]:
    """Verify full ``uv.lock`` coverage and extract vulnerabilities from ``pip-audit`` JSON.

    Args:
        report_json: Raw JSON string emitted by ``pip-audit -f json``.
        expected_packages: Expected ``(normalized_name, version)`` pairs from ``uv.lock``.

    Returns:
        List of formatted vulnerability strings (empty when zero advisories are reported).

    Raises:
        AuditDependencyError: If JSON is invalid, dependencies were skipped, or any
            external package/version from ``uv.lock`` is missing from the audit report.
    """
    try:
        payload = json.loads(report_json)
    except json.JSONDecodeError as exc:
        raise AuditDependencyError(f"Invalid JSON output from pip-audit: {exc}") from exc

    if not isinstance(payload, dict) or not isinstance(payload.get("dependencies"), list):
        raise AuditDependencyError("pip-audit JSON output is missing a 'dependencies' list.")

    audited_packages: set[tuple[str, str]] = set()
    skipped_entries: list[str] = []
    vulnerability_messages: list[str] = []

    for idx, entry in enumerate(payload["dependencies"]):
        if not isinstance(entry, dict):
            raise AuditDependencyError(f"Malformed dependency record #{idx} in pip-audit JSON.")

        raw_name = entry.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise AuditDependencyError(f"Dependency record #{idx} is missing a package name.")

        normalized_name = normalize_package_name(raw_name)
        skip_reason = entry.get("skip_reason")
        raw_version = entry.get("version")
        if skip_reason is not None or not isinstance(raw_version, str) or not raw_version.strip():
            reason = str(skip_reason or "missing version")
            skipped_entries.append(f"{normalized_name} ({reason})")
            continue

        version = raw_version.strip()
        audited_packages.add((normalized_name, version))

        vulns = entry.get("vulns", [])
        if not isinstance(vulns, list):
            raise AuditDependencyError(f"Malformed 'vulns' list for {normalized_name}=={version}.")
        for vuln in vulns:
            if isinstance(vuln, Mapping):
                vulnerability_messages.append(_format_vulnerability(normalized_name, version, vuln))
            else:
                vulnerability_messages.append(f"{normalized_name}=={version}: {vuln!r}")

    if skipped_entries:
        joined_skipped = ", ".join(sorted(skipped_entries))
        raise AuditDependencyError(f"pip-audit skipped locked dependencies: {joined_skipped}")

    missing_packages = sorted(expected_packages - audited_packages)
    if missing_packages:
        formatted_missing = ", ".join(f"{name}=={ver}" for name, ver in missing_packages)
        raise AuditDependencyError(
            f"Audit omitted {len(missing_packages)} external package(s) from uv.lock: "
            f"{formatted_missing}"
        )

    return vulnerability_messages


def build_pip_audit_command(
    *,
    repo_root: Path,
    target_dir: Path,
    pip_audit_spec: str | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    osv_url: str | None = None,
) -> list[str]:
    """Build the ``pip-audit`` command using the locked ``audit`` group by default.

    Args:
        repo_root: Repository root containing ``pyproject.toml`` and ``uv.lock``.
        target_dir: Directory containing the exported PEP 751 ``pylock.toml``.
        pip_audit_spec: Optional ``pip-audit`` package specification override. When omitted
            or matching the pinned entry in ``[dependency-groups].audit``, executes via
            ``uv run --locked --inexact --only-group audit``; otherwise falls back to
            ``uvx --from``.
        timeout: Socket timeout in seconds passed to ``pip-audit --timeout``.
        osv_url: Optional OSV query endpoint override passed to ``pip-audit --osv-url``.

    Returns:
        Argument vector to execute ``pip-audit`` in JSON output mode.

    Raises:
        AuditDependencyError: If ``pip_audit_spec`` is invalid or ``timeout`` is non-positive.
    """
    default_spec = load_default_pip_audit_spec(repo_root)
    resolved_spec = default_spec if pip_audit_spec is None else pip_audit_spec
    cleaned_spec = resolved_spec.strip()
    if not cleaned_spec or "--ignore-vuln" in cleaned_spec:
        raise AuditDependencyError(f"Invalid pip-audit package specification: {pip_audit_spec!r}")

    if timeout <= 0:
        raise AuditDependencyError(f"Timeout must be positive, got {timeout}.")

    if cleaned_spec == default_spec:
        audit_cmd = list(LOCKED_AUDIT_CMD_PREFIX)
    else:
        audit_cmd = ["uvx", "--from", cleaned_spec, "pip-audit"]

    audit_cmd.extend(
        [
            "--locked",
            "-s",
            "osv",
            "--timeout",
            str(timeout),
            "-f",
            "json",
        ]
    )
    if osv_url:
        audit_cmd.extend(["--osv-url", osv_url])
    audit_cmd.append(str(target_dir))
    return audit_cmd


def _is_transient_osv_failure(result: subprocess.CompletedProcess[str]) -> bool:
    """Return ``True`` when ``pip-audit`` failed due to a transient OSV or network error.

    Only non-zero exits with empty ``stdout`` and matching transient HTTP 5xx/429 or
    transport error messages in ``stderr`` are classified as retryable.
    """
    if result.returncode == 0 or result.stdout.strip():
        return False

    stderr = result.stderr.strip()
    if not stderr or _NON_TRANSIENT_STDERR_PATTERN.search(stderr):
        return False

    return _TRANSIENT_OSV_STDERR_PATTERN.search(stderr) is not None


def audit_locked_dependencies(
    *,
    repo_root: Path,
    pip_audit_spec: str | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    osv_url: str | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    retry_backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS,
    env: Mapping[str, str] | None = None,
    runner: CommandRunner | None = None,
    sleep_fn: SleepFn | None = None,
) -> int:
    """Verify ``uv.lock``, export PEP 751 ``pylock.toml``, and audit every external package.

    Args:
        repo_root: Repository root containing ``pyproject.toml`` and ``uv.lock``.
        pip_audit_spec: Optional ``pip-audit`` package specification override. When omitted
            or matching the pinned entry in ``[dependency-groups].audit``, runs from the
            locked ``audit`` dependency group; otherwise falls back to ``uvx --from``.
        timeout: Socket timeout in seconds passed to ``pip-audit --timeout``.
        osv_url: Optional OSV query endpoint override passed to ``pip-audit --osv-url``.
        max_attempts: Maximum number of ``pip-audit`` attempts for transient OSV/network
            failures (must be >= 1).
        retry_backoff_seconds: Base backoff delay in seconds before exponential retry
            backoff ``retry_backoff_seconds * (2 ** (attempt - 1))`` (must be >= 0).
        env: Optional environment mapping override.
        runner: Optional subprocess runner override for deterministic unit testing.
        sleep_fn: Optional sleep callback override (defaults to ``time.sleep``).

    Returns:
        ``0`` when all external packages in ``uv.lock`` are audited cleanly, or ``1`` otherwise.

    Raises:
        AuditDependencyError: If configuration, lock verification, export, or coverage fails.
    """
    resolved_root = repo_root.resolve()
    if not resolved_root.is_dir():
        raise AuditDependencyError(f"Repository root does not exist: {repo_root}")

    if max_attempts < 1:
        raise AuditDependencyError(f"max_attempts must be at least 1, got {max_attempts}.")

    if not math.isfinite(retry_backoff_seconds) or retry_backoff_seconds < 0:
        raise AuditDependencyError(
            f"retry_backoff_seconds must be a finite number >= 0, got {retry_backoff_seconds}."
        )

    active_env = dict(os.environ if env is None else env)
    uv_no_config = active_env.get("UV_NO_CONFIG", "").strip().lower()
    if uv_no_config not in FALSY_ENV_VALUES:
        raise AuditDependencyError(
            "UV_NO_CONFIG must not be enabled during workspace dependency audits."
        )

    # Validate pip-audit specification and timeout before invoking subprocesses.
    build_pip_audit_command(
        repo_root=resolved_root,
        target_dir=resolved_root,
        pip_audit_spec=pip_audit_spec,
        timeout=timeout,
        osv_url=osv_url,
    )

    expected_packages = collect_locked_external_packages(resolved_root / "uv.lock")
    exec_cmd = runner or _default_runner
    sleep = time.sleep if sleep_fn is None else sleep_fn

    lock_check = exec_cmd(["uv", "lock", "--check"], resolved_root, active_env)
    if lock_check.returncode != 0:
        detail = (lock_check.stderr or lock_check.stdout).strip() or str(lock_check.returncode)
        raise AuditDependencyError(f"uv lock --check failed: {detail}")

    with tempfile.TemporaryDirectory(prefix="imednet-pylock-") as temp_dir:
        temp_path = Path(temp_dir)
        pylock_path = temp_path / "pylock.toml"

        export_cmd = [
            "uv",
            "export",
            "--locked",
            "--all-packages",
            "--all-extras",
            "--all-groups",
            "--no-emit-workspace",
            "--format",
            "pylock.toml",
            "--output-file",
            str(pylock_path),
        ]
        export_res = exec_cmd(export_cmd, resolved_root, active_env)
        if export_res.returncode != 0:
            detail = (export_res.stderr or export_res.stdout).strip() or str(export_res.returncode)
            raise AuditDependencyError(f"uv export to pylock.toml failed: {detail}")

        if not pylock_path.is_file():
            raise AuditDependencyError(f"uv export did not write {pylock_path}")

        audit_cmd = build_pip_audit_command(
            repo_root=resolved_root,
            target_dir=temp_path,
            pip_audit_spec=pip_audit_spec,
            timeout=timeout,
            osv_url=osv_url,
        )

        attempt = 1
        while True:
            audit_res = exec_cmd(audit_cmd, resolved_root, active_env)
            if not _is_transient_osv_failure(audit_res) or attempt >= max_attempts:
                break
            delay = retry_backoff_seconds * (2 ** (attempt - 1))
            print(
                f"Warning: pip-audit encountered a transient OSV/network error on attempt "
                f"{attempt}/{max_attempts}; retrying in {delay:g}s...",
                file=sys.stderr,
            )
            sleep(delay)
            attempt += 1

    if not audit_res.stdout.strip() and audit_res.returncode != 0:
        detail = audit_res.stderr.strip() or f"exit status {audit_res.returncode}"
        raise AuditDependencyError(f"pip-audit failed without JSON output: {detail}")

    vulnerabilities = verify_audit_report(audit_res.stdout, expected_packages)
    if vulnerabilities:
        print(
            f"Error: Found {len(vulnerabilities)} vulnerability record(s) in uv.lock:",
            file=sys.stderr,
        )
        for item in vulnerabilities:
            print(f"  - {item}", file=sys.stderr)
        return 1

    if audit_res.returncode != 0:
        detail = audit_res.stderr.strip() or f"exit status {audit_res.returncode}"
        raise AuditDependencyError(f"pip-audit exited non-zero without findings: {detail}")

    print(
        f"Audited {len(expected_packages)} locked external packages in uv.lock "
        "with zero vulnerabilities."
    )
    return 0


def _build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for ``scripts/audit_dependencies.py``.

    Returns:
        Configured ``ArgumentParser`` instance.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Verify uv.lock consistency, export PEP 751 pylock.toml into an OS temporary "
            "directory, and audit 100% of external packages via the locked audit dependency "
            "group (uv run --locked --inexact --only-group audit pip-audit --locked -s osv)."
        )
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Path to the repository root containing pyproject.toml and uv.lock.",
    )
    parser.add_argument(
        "--pip-audit-spec",
        default=None,
        help=(
            "Optional pip-audit package spec override executed via 'uvx --from' when different "
            "from the pinned entry in [dependency-groups].audit (default: run from the locked "
            "'audit' dependency group)."
        ),
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"Socket timeout in seconds for pip-audit (default: {DEFAULT_TIMEOUT_SECONDS}).",
    )
    parser.add_argument(
        "--osv-url",
        default=None,
        help="Optional OSV API query URL override.",
    )
    parser.add_argument(
        "--max-attempts",
        type=int,
        default=DEFAULT_MAX_ATTEMPTS,
        help=(
            "Maximum pip-audit attempts for transient OSV/network failures "
            f"(default: {DEFAULT_MAX_ATTEMPTS})."
        ),
    )
    parser.add_argument(
        "--retry-backoff-seconds",
        type=float,
        default=DEFAULT_RETRY_BACKOFF_SECONDS,
        help=(
            "Base exponential backoff delay in seconds between transient retries "
            f"(default: {DEFAULT_RETRY_BACKOFF_SECONDS})."
        ),
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    runner: CommandRunner | None = None,
    sleep_fn: SleepFn | None = None,
) -> int:
    """CLI entrypoint for unified workspace lockfile auditing.

    Args:
        argv: Optional CLI argument sequence (defaults to ``sys.argv[1:]``).
        env: Optional environment variable mapping override.
        runner: Optional subprocess runner override for tests.
        sleep_fn: Optional sleep callback override for tests.

    Returns:
        Process exit status (``0`` when clean, ``1`` on vulnerabilities or audit errors).
    """
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if any(arg == "--ignore-vuln" or arg.startswith("--ignore-vuln=") for arg in raw_args):
        print(
            "Error: --ignore-vuln is forbidden for workspace dependency audits.",
            file=sys.stderr,
        )
        return 1

    args = _build_parser().parse_args(raw_args)
    try:
        return audit_locked_dependencies(
            repo_root=args.repo_root,
            pip_audit_spec=args.pip_audit_spec,
            timeout=args.timeout,
            osv_url=args.osv_url,
            max_attempts=args.max_attempts,
            retry_backoff_seconds=args.retry_backoff_seconds,
            env=env,
            runner=runner,
            sleep_fn=sleep_fn,
        )
    except AuditDependencyError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
