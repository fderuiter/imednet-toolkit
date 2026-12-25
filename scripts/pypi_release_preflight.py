#!/usr/bin/env python3
"""PyPI OIDC release preflight checks for publication state and core companion dependencies."""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PYPI_BASE_URL = "https://pypi.org"
USER_AGENT = "imednet-toolkit-release"
_PACKAGE_DIR_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]*$")
_REQ_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _normalize_dist_name(name: str) -> str:
    """Normalize a Python distribution name per PEP 503."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _query_http_status(url: str, *, timeout: float = 30.0) -> int:
    """Return the HTTP status code for a PyPI JSON metadata endpoint."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"PyPI metadata URL must be an http(s) URL, got: {url!r}")
    req = urllib.request.Request(  # noqa: S310  # Scheme validated as http(s) above
        url,
        headers={"Accept": "application/json", "User-Agent": USER_AGENT},
    )
    try:
        # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected  # Scheme validated as http(s) above
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310  # Scheme validated as http(s) above
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


def query_http_status(url: str, *, timeout: float = 30.0) -> int:
    """Return the HTTP status code for a validated http(s) PyPI JSON metadata URL."""
    return _query_http_status(url, timeout=timeout)


def check_publication_state(
    package_dir: str,
    *,
    repo_root: Path = ROOT,
    pypi_base_url: str = DEFAULT_PYPI_BASE_URL,
    timeout: float = 30.0,
) -> dict[str, str]:
    """Check whether a package version and its PyPI project already exist.

    Args:
        package_dir: Workspace directory name under ``packages/``.
        repo_root: Repository root directory.
        pypi_base_url: Base URL for the PyPI JSON API.
        timeout: HTTP request timeout in seconds.

    Returns:
        Mapping of output keys (``already_published``, ``project_exists``,
        ``package_name``, ``package_version``) to string values.

    Raises:
        ValueError: If ``package_dir`` is invalid or missing ``pyproject.toml``.
        RuntimeError: If PyPI returns an unexpected HTTP status or network error.
    """
    pyproject = repo_root / "packages" / package_dir / "pyproject.toml"
    if not _PACKAGE_DIR_RE.fullmatch(package_dir) or not pyproject.is_file():
        raise ValueError(f"Unexpected release package: {package_dir}")

    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    name = str(data["project"]["name"])
    version = str(data["project"]["version"])

    base_url = pypi_base_url.rstrip("/")
    quoted_name = urllib.parse.quote(name, safe="")
    quoted_version = urllib.parse.quote(version, safe="")
    release_url = f"{base_url}/pypi/{quoted_name}/{quoted_version}/json"
    project_url = f"{base_url}/pypi/{quoted_name}/json"

    try:
        release_status = _query_http_status(release_url, timeout=timeout)
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Failed to query PyPI metadata at {release_url}: {exc}") from exc

    if release_status == 200:
        already_published = "true"
        project_exists = "true"
        print(
            f"{name}=={version} is already published on PyPI ({release_url}); "
            "skipping attestation and upload."
        )
    elif release_status == 404:
        already_published = "false"
        try:
            project_status = _query_http_status(project_url, timeout=timeout)
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Failed to query PyPI metadata at {project_url}: {exc}") from exc

        if project_status == 200:
            project_exists = "true"
            print(
                f"{name}=={version} is not yet published on PyPI ({release_url}), "
                f"but project {name} already exists ({project_url}); proceeding with publish."
            )
        elif project_status == 404:
            project_exists = "false"
            print(
                f"{name} is a new project on PyPI ({project_url} returned HTTP 404); "
                "proceeding with first-time OIDC publish (requires Pending Trusted Publisher)."
            )
        else:
            raise RuntimeError(
                f"Unexpected HTTP status {project_status} from PyPI metadata endpoint {project_url}"
            )
    else:
        raise RuntimeError(
            f"Unexpected HTTP status {release_status} from PyPI metadata endpoint {release_url}"
        )

    return {
        "already_published": already_published,
        "project_exists": project_exists,
        "package_name": name,
        "package_version": version,
    }


def discover_core_companion_distributions(repo_root: Path = ROOT) -> list[str]:
    """Return sorted workspace companion distribution names referenced by core extras.

    Args:
        repo_root: Repository root directory.

    Returns:
        Sorted list of companion PyPI distribution names referenced in
        ``packages/core/pyproject.toml`` ``[project.optional-dependencies]``.
    """
    packages_dir = repo_root / "packages"
    workspace_by_norm: dict[str, str] = {}
    for pyproject in packages_dir.glob("*/pyproject.toml"):
        if pyproject.parent.name == "core":
            continue
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        dist_name = str(data["project"]["name"])
        workspace_by_norm[_normalize_dist_name(dist_name)] = dist_name

    core_data = tomllib.loads(
        (packages_dir / "core" / "pyproject.toml").read_text(encoding="utf-8")
    )
    optional_deps = core_data.get("project", {}).get("optional-dependencies", {})

    referenced: set[str] = set()
    for requirements in optional_deps.values():
        for req in requirements:
            match = _REQ_NAME_RE.match(str(req))
            if not match:
                continue
            norm = _normalize_dist_name(match.group(1))
            if norm in workspace_by_norm:
                referenced.add(workspace_by_norm[norm])

    return sorted(referenced)


def verify_core_companions_on_pypi(
    *,
    repo_root: Path = ROOT,
    pypi_base_url: str = DEFAULT_PYPI_BASE_URL,
    retries: int = 6,
    retry_delay: float = 10.0,
    timeout: float = 30.0,
    allow_unregistered: bool = False,
) -> list[str]:
    """Verify every companion distribution referenced by core extras exists on PyPI.

    Args:
        repo_root: Repository root directory.
        pypi_base_url: Base URL for the PyPI JSON API.
        retries: Maximum HTTP attempts per companion package.
        retry_delay: Delay in seconds between retries.
        timeout: HTTP request timeout in seconds.
        allow_unregistered: When True, treat HTTP 404 companion responses as
            non-blocking warnings while still failing on unexpected HTTP status
            codes and network errors.

    Returns:
        List of failure messages (empty when all referenced companions exist on PyPI
        or are allowed as unregistered HTTP 404 companions).
    """
    if retries < 1:
        raise ValueError(f"retries must be >= 1, got {retries}")
    if retry_delay < 0:
        raise ValueError(f"retry_delay must be >= 0, got {retry_delay}")

    companions = discover_core_companion_distributions(repo_root)
    base_url = pypi_base_url.rstrip("/")
    failures: list[str] = []
    unregistered: list[str] = []

    for dist_name in companions:
        url = f"{base_url}/pypi/{urllib.parse.quote(dist_name, safe='')}/json"
        last_error: str | None = None
        last_status: int | None = None
        for attempt in range(1, retries + 1):
            try:
                status = _query_http_status(url, timeout=timeout)
            except urllib.error.URLError as exc:
                last_status = None
                last_error = f"{dist_name}: request error ({exc})"
            else:
                last_status = status
                if status == 200:
                    print(f"OK: core companion dependency '{dist_name}' exists on PyPI ({url})")
                    last_error = None
                    break
                last_error = f"{dist_name}: HTTP {status} at {url}"

            if attempt < retries:
                print(
                    f"Retry {attempt}/{retries - 1} waiting for core companion '{dist_name}' "
                    f"on PyPI after: {last_error}",
                    file=sys.stderr,
                )
                if retry_delay > 0:
                    time.sleep(retry_delay)

        if last_error is not None:
            if allow_unregistered and last_status == 404:
                unregistered.append(dist_name)
                print(
                    f"WARNING: core companion dependency '{dist_name}' is not registered on PyPI "
                    f"({url} returned HTTP 404); continuing core publish.",
                    file=sys.stderr,
                )
            else:
                failures.append(last_error)

    if unregistered:
        missing_list = ", ".join(unregistered)
        print(
            "::warning title=Unregistered core companion packages::"
            f"Unregistered core companion distributions returned HTTP 404 on PyPI: {missing_list}. "
            "Continuing core publish; register Pending Trusted Publishers via "
            "'bash scripts/wizards/setup-pypi-oidc.sh' to publish companion packages."
        )

    return failures


def _build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for PyPI release preflight operations."""
    parser = argparse.ArgumentParser(
        description="Run PyPI OIDC publication state and core companion preflight checks."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--check-state",
        action="store_true",
        help="Check PyPI release and project existence for PACKAGE and write GITHUB_OUTPUT.",
    )
    mode.add_argument(
        "--verify-core-companions",
        action="store_true",
        help="Verify all companion distributions referenced by packages/core exist on PyPI.",
    )
    parser.add_argument(
        "--package",
        default=None,
        help="Workspace package directory name under packages/ (defaults to PACKAGE env var).",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=ROOT,
        help="Repository root directory.",
    )
    parser.add_argument(
        "--pypi-base-url",
        default=None,
        help="PyPI base URL (defaults to PYPI_BASE_URL env var or https://pypi.org).",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=6,
        help="Retries for --verify-core-companions (default: 6).",
    )
    parser.add_argument(
        "--retry-delay",
        type=float,
        default=10.0,
        help="Retry delay in seconds for --verify-core-companions (default: 10.0).",
    )
    parser.add_argument(
        "--allow-unregistered-companions",
        action="store_true",
        help=(
            "Treat HTTP 404 companion responses as non-blocking warnings during "
            "--verify-core-companions while still failing on unexpected HTTP statuses "
            "and network errors."
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for PyPI release preflight checks."""
    args = _build_parser().parse_args(argv)
    base_url = args.pypi_base_url or os.environ.get("PYPI_BASE_URL", DEFAULT_PYPI_BASE_URL)

    if args.check_state:
        package_dir = args.package or os.environ.get("PACKAGE", "")
        try:
            outputs = check_publication_state(
                package_dir,
                repo_root=args.repo_root,
                pypi_base_url=base_url,
            )
        except (ValueError, RuntimeError) as exc:
            print(str(exc), file=sys.stderr)
            return 1

        github_output = os.environ.get("GITHUB_OUTPUT")
        if github_output:
            with Path(github_output).open("a", encoding="utf-8") as fh:
                fh.writelines(f"{key}={value}\n" for key, value in outputs.items())
        return 0

    failures = verify_core_companions_on_pypi(
        repo_root=args.repo_root,
        pypi_base_url=base_url,
        retries=args.retries,
        retry_delay=args.retry_delay,
        allow_unregistered=args.allow_unregistered_companions,
    )
    if failures:
        print(
            "Blocking 'core' PyPI publish because required companion distributions are missing:",
            file=sys.stderr,
        )
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        print(
            "Register Pending Trusted Publishers at https://pypi.org/manage/account/publishing/ "
            "(or run 'bash scripts/wizards/setup-pypi-oidc.sh') and publish companions first.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
