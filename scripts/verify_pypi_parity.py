#!/usr/bin/env python3
"""Verify PyPI distribution parity with .release-please-manifest.json and smoke-test README quick start."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST_PATH = ROOT / ".release-please-manifest.json"
DEFAULT_CONFIG_PATH = ROOT / "release-please-config.json"
DEFAULT_CORE_PYPROJECT_PATH = ROOT / "packages" / "core" / "pyproject.toml"
DEFAULT_README_PATH = ROOT / "README.md"
DEFAULT_PYPI_BASE_URL = "https://pypi.org"
USER_AGENT = "imednet-toolkit-pypi-parity"

CLI_QUICK_START_COMMANDS: tuple[tuple[str, ...], ...] = (
    ("profile", "add", "demo", "--simulation-mode", "--study-key", "DEMO-STUDY", "--use"),
    ("studies", "use", "DEMO-STUDY"),
    ("--no-interactive", "studies", "list"),
    ("auth", "status"),
)

_REQUIREMENT_NAME_RE = re.compile(r"^\s*([A-Za-z0-9_.-]+)")

_QUICK_START_SECTION_RE = re.compile(
    r"^##\s+Quick Start\b.*?(?=^##\s+|\Z)", re.MULTILINE | re.DOTALL
)
_PYTHON_FENCE_RE = re.compile(r"```python\s*\n(.*?)\n```", re.DOTALL)
_EXPECTED_OUTPUT_RE = re.compile(r"Expected output:\s*\n+```(?:text)?\s*\n(.*?)\n```", re.DOTALL)
_DOCUMENTED_EXTRA_RE = re.compile(r'pip\s+install\s+["\']?imednet\[([A-Za-z0-9_.-]+)\]["\']?')


@dataclass(frozen=True)
class ExpectedDistribution:
    """Expected PyPI distribution name and version from release-please metadata."""

    workspace_path: str
    package_name: str
    version: str


@dataclass(frozen=True)
class QuickStartSnippet:
    """Extracted README.md quick start Python snippet and expected stdout."""

    code: str
    expected_output: str


def load_expected_distributions(
    manifest_path: Path = DEFAULT_MANIFEST_PATH,
    config_path: Path = DEFAULT_CONFIG_PATH,
) -> list[ExpectedDistribution]:
    """Load expected PyPI package names and versions from release-please files."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    config = json.loads(config_path.read_text(encoding="utf-8"))

    if not isinstance(manifest, dict) or not manifest:
        raise ValueError(f"Expected non-empty JSON object in {manifest_path}")

    packages_cfg = config.get("packages")
    if not isinstance(packages_cfg, dict):
        raise ValueError(f"Missing 'packages' mapping in {config_path}")

    distributions: list[ExpectedDistribution] = []
    for workspace_path, version in manifest.items():
        if (
            not isinstance(workspace_path, str)
            or not isinstance(version, str)
            or not version.strip()
        ):
            raise ValueError(
                f"Invalid manifest entry in {manifest_path}: {workspace_path!r} -> {version!r}"
            )
        pkg_cfg = packages_cfg.get(workspace_path)
        if not isinstance(pkg_cfg, dict):
            raise ValueError(
                f"Workspace path {workspace_path!r} in {manifest_path} is missing from {config_path}"
            )
        package_name = pkg_cfg.get("package-name")
        if not isinstance(package_name, str) or not package_name.strip():
            raise ValueError(f"Missing package-name for {workspace_path!r} in {config_path}")
        distributions.append(
            ExpectedDistribution(
                workspace_path=workspace_path,
                package_name=package_name.strip(),
                version=version.strip(),
            )
        )

    return distributions


def _validate_base_url(base_url: str) -> str:
    cleaned = base_url.strip().rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"PyPI base URL must be an http(s) URL, got: {base_url!r}")
    return cleaned


def _fetch_pypi_release_json(
    base_url: str,
    package_name: str,
    version: str,
    *,
    timeout: float = 30.0,
) -> tuple[int, Mapping[str, object] | None]:
    url = (
        f"{base_url}/pypi/"
        f"{urllib.parse.quote(package_name, safe='')}/"
        f"{urllib.parse.quote(version, safe='')}/json"
    )
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"PyPI release URL must be an http(s) URL, got: {url!r}")
    req = urllib.request.Request(  # noqa: S310  # Scheme validated as http(s) above
        url,
        headers={"Accept": "application/json", "User-Agent": USER_AGENT},
    )
    try:
        # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected  # Scheme validated as http(s) above
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310  # Scheme validated as http(s) above
            payload = json.loads(resp.read().decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError(f"Unexpected non-object JSON payload from {url}")
            return int(resp.status), payload
    except urllib.error.HTTPError as exc:
        return int(exc.code), None


def verify_pypi_parity(
    distributions: Sequence[ExpectedDistribution],
    *,
    pypi_base_url: str = DEFAULT_PYPI_BASE_URL,
    retries: int = 6,
    retry_delay: float = 10.0,
    timeout: float = 30.0,
) -> list[str]:
    """Verify every expected distribution resolves to HTTP 200 with matching version on PyPI."""
    if retries < 1:
        raise ValueError(f"retries must be >= 1, got {retries}")
    if retry_delay < 0:
        raise ValueError(f"retry_delay must be >= 0, got {retry_delay}")

    base_url = _validate_base_url(pypi_base_url)
    failures: list[str] = []

    for dist in distributions:
        last_error: str | None = None
        for attempt in range(1, retries + 1):
            try:
                status, payload = _fetch_pypi_release_json(
                    base_url,
                    dist.package_name,
                    dist.version,
                    timeout=timeout,
                )
            except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
                last_error = f"{dist.package_name}=={dist.version}: request error ({exc})"
            else:
                if status == 200 and payload is not None:
                    info = payload.get("info")
                    live_version = info.get("version") if isinstance(info, dict) else None
                    if live_version == dist.version:
                        print(
                            f"OK: {dist.package_name}=={dist.version} "
                            f"({dist.workspace_path}) confirmed on PyPI"
                        )
                        last_error = None
                        break
                    last_error = (
                        f"{dist.package_name}=={dist.version}: PyPI returned version "
                        f"{live_version!r} instead of {dist.version!r}"
                    )
                else:
                    last_error = f"{dist.package_name}=={dist.version}: HTTP {status}"

            if attempt < retries:
                print(
                    f"Retry {attempt}/{retries - 1} for {dist.package_name}=={dist.version} "
                    f"after failure: {last_error}",
                    file=sys.stderr,
                )
                if retry_delay > 0:
                    time.sleep(retry_delay)

        if last_error is not None:
            failures.append(last_error)

    return failures


def extract_documented_core_extras(readme_path: Path = DEFAULT_README_PATH) -> list[str]:
    """Extract documented ``pip install "imednet[<extra>]"`` extras from README.md."""
    text = readme_path.read_text(encoding="utf-8")
    extras = sorted(set(_DOCUMENTED_EXTRA_RE.findall(text)))
    if not extras:
        raise ValueError(f"Could not locate documented imednet[...] extras in {readme_path}")
    return extras


def _normalize_dist_name(name: str) -> str:
    return name.strip().lower().replace("_", "-")


def extract_standalone_core_extras(
    core_pyproject_path: Path = DEFAULT_CORE_PYPROJECT_PATH,
    config_path: Path = DEFAULT_CONFIG_PATH,
) -> list[str]:
    """Return extras from packages/core/pyproject.toml that do not depend on companion packages."""
    config = json.loads(config_path.read_text(encoding="utf-8"))
    packages_cfg = config.get("packages")
    if not isinstance(packages_cfg, dict):
        raise ValueError(f"Missing 'packages' mapping in {config_path}")

    companion_names = {
        _normalize_dist_name(pkg_name)
        for pkg_cfg in packages_cfg.values()
        if isinstance(pkg_cfg, dict)
        and isinstance((pkg_name := pkg_cfg.get("package-name")), str)
        and _normalize_dist_name(pkg_name) != "imednet"
    }

    pyproject = tomllib.loads(core_pyproject_path.read_text(encoding="utf-8"))
    project = pyproject.get("project")
    optional_deps = project.get("optional-dependencies") if isinstance(project, dict) else None
    if not isinstance(optional_deps, dict) or not optional_deps:
        raise ValueError(f"Missing [project.optional-dependencies] in {core_pyproject_path}")

    standalone: list[str] = []
    for extra, deps in optional_deps.items():
        if not isinstance(extra, str) or not isinstance(deps, list):
            continue
        dep_names: set[str] = set()
        for dep in deps:
            if not isinstance(dep, str):
                continue
            match = _REQUIREMENT_NAME_RE.match(dep)
            if match is not None:
                dep_names.add(_normalize_dist_name(match.group(1)))
        if dep_names.isdisjoint(companion_names):
            standalone.append(extra)

    if not standalone:
        raise ValueError(f"Could not locate standalone core extras in {core_pyproject_path}")
    return sorted(standalone)


def _version_sort_key(version: str) -> tuple[int, ...]:
    """Convert a version string into a comparable numeric tuple."""
    parts = [int(part) for part in re.findall(r"\d+", version)]
    if not parts:
        raise ValueError(f"Invalid version string: {version!r}")
    return tuple(parts)


def _is_version_older(actual: str, expected: str) -> bool:
    """Return True if *actual* is older than *expected*."""
    try:
        from packaging.version import Version

        return Version(actual) < Version(expected)
    except Exception:
        return _version_sort_key(actual) < _version_sort_key(expected)


def _resolve_pip_command(python_executable: str = sys.executable) -> list[str]:
    """Resolve an executable pip invocation for dry-run resolution checks."""
    probe = subprocess.run(
        [python_executable, "-m", "pip", "--version"],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode == 0:
        return [python_executable, "-m", "pip"]
    for candidate in ("pip3", "pip"):
        resolved = shutil.which(candidate)
        if resolved:
            return [resolved]
    raise RuntimeError("pip executable not found in Python environment or PATH.")


def verify_documented_extras_dry_run(
    core_version: str,
    *,
    readme_path: Path = DEFAULT_README_PATH,
    extras: Sequence[str] | None = None,
    core_extras_only: bool = False,
    core_pyproject_path: Path = DEFAULT_CORE_PYPROJECT_PATH,
    config_path: Path = DEFAULT_CONFIG_PATH,
    python_executable: str = sys.executable,
    pip_command: Sequence[str] | None = None,
    index_url: str | None = None,
    find_links: Path | None = None,
    no_index: bool = False,
) -> list[str]:
    """Run ``pip install --dry-run`` for documented ``imednet[...]`` extras.

    Fails if resolution fails or backtracks ``imednet`` to a version older than
    ``core_version``. When ``core_extras_only`` is True, filters to standalone
    extras defined in ``packages/core/pyproject.toml`` that do not depend on
    companion workspace packages.
    """
    target_extras = (
        list(extras) if extras is not None else extract_documented_core_extras(readme_path)
    )
    if core_extras_only:
        standalone_extras = set(
            extract_standalone_core_extras(
                core_pyproject_path=core_pyproject_path,
                config_path=config_path,
            )
        )
        target_extras = [extra for extra in target_extras if extra in standalone_extras]
        if not target_extras:
            raise ValueError("No standalone core extras remained after --core-extras-only filter.")
    pip_cmd = (
        list(pip_command) if pip_command is not None else _resolve_pip_command(python_executable)
    )
    failures: list[str] = []

    with tempfile.TemporaryDirectory(prefix="imednet-extras-dry-run-") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        for extra in target_extras:
            requirement = f"imednet[{extra}]"
            report_path = tmp_dir / f"report-{extra}.json"
            cmd = [
                *pip_cmd,
                "install",
                "--dry-run",
                "--ignore-installed",
                "--no-cache-dir",
                "--quiet",
                "--report",
                str(report_path),
            ]
            if no_index:
                cmd.append("--no-index")
            if index_url:
                cmd.extend(["--index-url", _validate_base_url(index_url)])
            if find_links is not None:
                cmd.extend(["--find-links", str(find_links.resolve())])
            cmd.append(requirement)

            proc = subprocess.run(
                cmd,
                cwd=tmp_dir,
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout).strip() or f"exit code {proc.returncode}"
                failures.append(f"{requirement}: pip dry-run failed ({detail})")
                continue

            if not report_path.is_file():
                failures.append(f"{requirement}: pip dry-run did not produce a JSON report")
                continue

            try:
                report = json.loads(report_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                failures.append(f"{requirement}: invalid JSON report ({exc})")
                continue

            install_entries = report.get("install", []) if isinstance(report, dict) else []
            resolved_core_version: str | None = None
            for entry in install_entries:
                if not isinstance(entry, dict):
                    continue
                metadata = entry.get("metadata")
                if not isinstance(metadata, dict):
                    continue
                dist_name = str(metadata.get("name", "")).strip().lower().replace("_", "-")
                if dist_name == "imednet":
                    raw_version = metadata.get("version")
                    if isinstance(raw_version, str) and raw_version.strip():
                        resolved_core_version = raw_version.strip()
                    break

            if resolved_core_version is None:
                failures.append(f"{requirement}: pip dry-run report did not resolve 'imednet'")
                continue

            if _is_version_older(resolved_core_version, core_version):
                failures.append(
                    f"{requirement}: resolved imednet=={resolved_core_version}, "
                    f"older than manifest version {core_version} (silent backtracking detected)"
                )
                continue

            print(f"OK: pip dry-run for {requirement} resolved imednet=={resolved_core_version}")

    return failures


def extract_readme_quick_start(readme_path: Path = DEFAULT_README_PATH) -> QuickStartSnippet:
    """Extract the README.md Quick Start simulation snippet and its expected output."""
    text = readme_path.read_text(encoding="utf-8")
    section_match = _QUICK_START_SECTION_RE.search(text)
    if section_match is None:
        raise ValueError(f"Could not locate '## Quick Start' section in {readme_path}")
    section = section_match.group(0)

    python_blocks = _PYTHON_FENCE_RE.findall(section)
    snippet_code = next(
        (block.strip() for block in python_blocks if "simulation_mode=True" in block),
        None,
    )
    if not snippet_code:
        raise ValueError(
            f"Could not locate Python quick start snippet using simulation_mode=True in {readme_path}"
        )

    expected_match = _EXPECTED_OUTPUT_RE.search(section)
    if expected_match is None or not expected_match.group(1).strip():
        raise ValueError(f"Could not locate 'Expected output:' block in {readme_path}")

    return QuickStartSnippet(
        code=snippet_code,
        expected_output=expected_match.group(1).strip(),
    )


def _venv_python_path(venv_dir: Path) -> Path:
    unix_python = venv_dir / "bin" / "python"
    if unix_python.exists():
        return unix_python
    win_python = venv_dir / "Scripts" / "python.exe"
    if win_python.exists():
        return win_python
    raise FileNotFoundError(f"Could not locate Python executable inside venv: {venv_dir}")


def _venv_cli_path(venv_dir: Path, script_name: str = "imednet") -> Path:
    unix_cli = venv_dir / "bin" / script_name
    if unix_cli.exists():
        return unix_cli
    for win_name in (f"{script_name}.exe", script_name):
        win_cli = venv_dir / "Scripts" / win_name
        if win_cli.exists():
            return win_cli
    raise FileNotFoundError(
        f"Could not locate {script_name!r} CLI executable inside venv: {venv_dir}"
    )


def run_quick_start_smoke_test(
    core_version: str,
    *,
    readme_path: Path = DEFAULT_README_PATH,
    python_executable: str = sys.executable,
    index_url: str | None = None,
    find_links: Path | None = None,
    no_index: bool = False,
) -> str:
    """Install imednet==<core_version> in an isolated venv and run the README quick start snippet."""
    uv_bin = shutil.which("uv")
    if uv_bin is None:
        raise RuntimeError("uv executable not found in PATH.")

    snippet = extract_readme_quick_start(readme_path)
    requirement = f"imednet=={core_version}"

    with tempfile.TemporaryDirectory(prefix="imednet-pypi-smoke-") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        venv_dir = tmp_dir / "venv"

        venv_proc = subprocess.run(
            [uv_bin, "venv", str(venv_dir), "--python", python_executable],
            cwd=tmp_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        if venv_proc.returncode != 0:
            raise RuntimeError(
                f"Failed to create isolated venv:\n{venv_proc.stdout}\n{venv_proc.stderr}"
            )

        venv_python = _venv_python_path(venv_dir)
        install_cmd = [
            uv_bin,
            "pip",
            "install",
            "--no-cache",
            "--python",
            str(venv_python),
        ]
        if no_index:
            install_cmd.append("--no-index")
        if index_url:
            install_cmd.extend(["--index-url", _validate_base_url(index_url)])
        if find_links is not None:
            install_cmd.extend(["--find-links", str(find_links.resolve())])
        install_cmd.append(requirement)

        install_proc = subprocess.run(
            install_cmd,
            cwd=tmp_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        if install_proc.returncode != 0:
            raise RuntimeError(
                f"Failed to install {requirement} in isolated venv:\n"
                f"{install_proc.stdout}\n{install_proc.stderr}"
            )

        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"PYTHONPATH", "VIRTUAL_ENV", "PYTHONHOME"}
        }
        run_proc = subprocess.run(
            [str(venv_python), "-I", "-c", snippet.code],
            cwd=tmp_dir,
            env=clean_env,
            capture_output=True,
            text=True,
            check=False,
        )
        if run_proc.returncode != 0:
            raise RuntimeError(
                f"README quick start snippet exited with code {run_proc.returncode}:\n"
                f"{run_proc.stdout}\n{run_proc.stderr}"
            )

        actual_output = run_proc.stdout.strip()
        if actual_output != snippet.expected_output:
            raise RuntimeError(
                f"README quick start output mismatch: expected {snippet.expected_output!r}, "
                f"got {actual_output!r}"
            )

        print(f"OK: README quick start smoke test passed for {requirement}: {actual_output}")

        venv_cli = _venv_cli_path(venv_dir)
        cli_env = {k: v for k, v in clean_env.items() if not k.startswith("IMEDNET_")}
        cli_env["HOME"] = str(tmp_dir)
        cli_env["XDG_CONFIG_HOME"] = str(tmp_dir)

        for cli_args in CLI_QUICK_START_COMMANDS:
            cli_proc = subprocess.run(
                [str(venv_cli), *cli_args],
                cwd=tmp_dir,
                env=cli_env,
                capture_output=True,
                text=True,
                check=False,
            )
            if cli_proc.returncode != 0:
                rendered = " ".join(("imednet", *cli_args))
                raise RuntimeError(
                    f"CLI quick start command '{rendered}' exited with code "
                    f"{cli_proc.returncode}:\n{cli_proc.stdout}\n{cli_proc.stderr}"
                )

        print(f"OK: CLI quick start smoke test passed for {requirement}")
        return actual_output


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Verify that all versions in .release-please-manifest.json are published on PyPI "
            "and smoke-test the README.md quick start snippet in an isolated virtual environment."
        )
    )
    parser.add_argument(
        "--manifest-path",
        type=Path,
        default=DEFAULT_MANIFEST_PATH,
        help="Path to .release-please-manifest.json.",
    )
    parser.add_argument(
        "--config-path",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="Path to release-please-config.json.",
    )
    parser.add_argument(
        "--workspace-path",
        action="append",
        default=[],
        help="Check only this workspace package path. Repeat to check multiple packages.",
    )
    parser.add_argument(
        "--readme-path",
        type=Path,
        default=DEFAULT_README_PATH,
        help="Path to README.md containing the quick start snippet.",
    )
    parser.add_argument(
        "--pypi-base-url",
        default=DEFAULT_PYPI_BASE_URL,
        help="Base URL for PyPI JSON API checks (default: https://pypi.org).",
    )
    parser.add_argument(
        "--index-url",
        default=None,
        help="Optional PEP 503 index URL for isolated smoke-test installation.",
    )
    parser.add_argument(
        "--find-links",
        type=Path,
        default=None,
        help="Optional local wheel directory for isolated smoke-test installation.",
    )
    parser.add_argument(
        "--no-index",
        action="store_true",
        help="Disable PyPI index lookup during isolated smoke-test installation.",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=6,
        help="Number of PyPI JSON API attempts per package (default: 6).",
    )
    parser.add_argument(
        "--retry-delay",
        type=float,
        default=10.0,
        help="Seconds to wait between PyPI JSON API retries (default: 10.0).",
    )
    parser.add_argument(
        "--skip-smoke-test",
        action="store_true",
        help="Skip isolated README quick start smoke test and extras dry-run checks.",
    )
    parser.add_argument(
        "--skip-extras-check",
        action="store_true",
        help="Skip pip install --dry-run checks for documented imednet[...] extras.",
    )
    parser.add_argument(
        "--core-extras-only",
        action="store_true",
        help=(
            "Restrict pip install --dry-run extras checks to standalone core extras "
            "that do not depend on companion workspace packages."
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for PyPI parity and README quick start verification."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    distributions = load_expected_distributions(
        manifest_path=args.manifest_path,
        config_path=args.config_path,
    )
    if args.workspace_path:
        selected = set(args.workspace_path)
        unknown = selected - {dist.workspace_path for dist in distributions}
        if unknown:
            parser.error(f"Unknown workspace paths: {', '.join(sorted(unknown))}")
        distributions = [dist for dist in distributions if dist.workspace_path in selected]

    failures = verify_pypi_parity(
        distributions,
        pypi_base_url=args.pypi_base_url,
        retries=args.retries,
        retry_delay=args.retry_delay,
    )
    if failures:
        print("PyPI parity check failed:", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        return 1

    if not args.skip_smoke_test:
        core_dist = next((d for d in distributions if d.package_name == "imednet"), None)
        if core_dist is None and args.workspace_path:
            return 0
        if core_dist is None:
            print("Expected 'imednet' distribution in release-please manifest.", file=sys.stderr)
            return 1
        if not args.skip_extras_check:
            try:
                extras_failures = verify_documented_extras_dry_run(
                    core_dist.version,
                    readme_path=args.readme_path,
                    core_extras_only=args.core_extras_only,
                    config_path=args.config_path,
                    index_url=args.index_url,
                    find_links=args.find_links,
                    no_index=args.no_index,
                )
            except (RuntimeError, ValueError, FileNotFoundError) as exc:
                print(f"Extras dry-run check failed: {exc}", file=sys.stderr)
                return 1
            if extras_failures:
                print("Extras dry-run resolution check failed:", file=sys.stderr)
                for failure in extras_failures:
                    print(f"  - {failure}", file=sys.stderr)
                return 1
        try:
            run_quick_start_smoke_test(
                core_dist.version,
                readme_path=args.readme_path,
                index_url=args.index_url,
                find_links=args.find_links,
                no_index=args.no_index,
            )
        except (RuntimeError, ValueError, FileNotFoundError) as exc:
            print(f"Quick start smoke test failed: {exc}", file=sys.stderr)
            return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
