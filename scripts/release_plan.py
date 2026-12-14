#!/usr/bin/env python3
"""Select release-impacted workspace packages from .release-please-manifest.json diffs."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

DEFAULT_MANIFEST_PATH = ".release-please-manifest.json"
_SAFE_GIT_REF_RE = re.compile(r"^[A-Za-z0-9_.~^/@{}\-]+$")


def _normalize_manifest_key(raw_key: str) -> str:
    """Normalize path separators and leading/trailing slashes on manifest keys."""
    normalized = raw_key.strip().replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.strip("/")


def _extract_package_dir(manifest_key: str) -> str | None:
    """Extract the workspace package directory name from a 'packages/<pkg>' manifest key."""
    normalized = _normalize_manifest_key(manifest_key)
    parts = normalized.split("/")
    if len(parts) == 2 and parts[0] == "packages" and parts[1]:
        return parts[1]
    return None


def discover_active_packages(repo_root: Path) -> list[str]:
    """Return active workspace package directory names sorted deterministically."""
    packages_dir = repo_root / "packages"
    if not packages_dir.is_dir():
        return []
    return sorted(
        pyproject.parent.name
        for pyproject in packages_dir.glob("*/pyproject.toml")
        if pyproject.is_file()
    )


def plan_release_packages(
    base_manifest: Mapping[str, Any],
    head_manifest: Mapping[str, Any],
    active_packages: Sequence[str],
) -> list[str]:
    """Select active workspace packages whose manifest version changed or appeared in HEAD."""
    active_set = set(active_packages)

    base_versions: dict[str, str] = {}
    for raw_key, raw_version in base_manifest.items():
        if not isinstance(raw_key, str) or not isinstance(raw_version, str):
            raise ValueError("Manifest entries must map string paths to string versions.")
        pkg_dir = _extract_package_dir(raw_key)
        if pkg_dir is not None:
            base_versions[pkg_dir] = raw_version.strip()

    bumped_packages: set[str] = set()
    for raw_key, raw_version in head_manifest.items():
        if not isinstance(raw_key, str) or not isinstance(raw_version, str):
            raise ValueError("Manifest entries must map string paths to string versions.")
        cleaned_version = raw_version.strip()
        if not cleaned_version:
            raise ValueError(f"Manifest entry {raw_key!r} has an empty version string.")

        pkg_dir = _extract_package_dir(raw_key)
        if pkg_dir is None or pkg_dir not in active_set:
            continue

        prior_version = base_versions.get(pkg_dir)
        if prior_version is None or prior_version != cleaned_version:
            bumped_packages.add(pkg_dir)

    return [pkg for pkg in active_packages if pkg in bumped_packages]


def validate_git_ref(ref: str) -> str:
    """Validate a git revision string to prevent option or range injection."""
    cleaned = ref.strip()
    if (
        not cleaned
        or cleaned.startswith("-")
        or ".." in cleaned
        or ":" in cleaned
        or not _SAFE_GIT_REF_RE.fullmatch(cleaned)
    ):
        raise ValueError(f"Unsafe or invalid git revision: {ref!r}")
    return cleaned


def _validate_manifest_relpath(manifest_path: str) -> str:
    """Validate a repository-relative manifest file path for git object lookup."""
    normalized = manifest_path.strip().replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    parts = [part for part in normalized.split("/") if part]
    if (
        not normalized
        or normalized.startswith(("/", "-"))
        or ":" in normalized
        or "\x00" in normalized
        or any(part == ".." for part in parts)
    ):
        raise ValueError(f"Unsafe or invalid manifest path: {manifest_path!r}")
    return "/".join(parts)


def _run_git(args: Sequence[str], repo_root: Path) -> subprocess.CompletedProcess[str]:
    """Execute git with explicit argument vectors and no shell interpolation."""
    git_bin = shutil.which("git")
    if git_bin is None:
        raise RuntimeError("git executable not found in PATH.")
    return subprocess.run(
        [git_bin, *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _commit_exists(ref: str, repo_root: Path) -> bool:
    """Return True when ref resolves to a commit object in repo_root."""
    proc = _run_git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], repo_root)
    return proc.returncode == 0


def _is_unshallow_root_commit(head_ref: str, repo_root: Path) -> bool:
    """Return True only when head_ref is a genuine root commit in a non-shallow checkout."""
    shallow_proc = _run_git(["rev-parse", "--is-shallow-repository"], repo_root)
    if shallow_proc.returncode != 0 or shallow_proc.stdout.strip() == "true":
        return False
    parents_proc = _run_git(["rev-list", "--parents", "-n", "1", head_ref], repo_root)
    if parents_proc.returncode != 0:
        return False
    return len(parents_proc.stdout.strip().split()) == 1


def load_manifest_at_ref(
    ref: str,
    repo_root: Path,
    manifest_path: str = DEFAULT_MANIFEST_PATH,
) -> dict[str, str]:
    """Load a JSON release-please manifest mapping from a git commit tree."""
    safe_ref = validate_git_ref(ref)
    safe_manifest = _validate_manifest_relpath(manifest_path)

    if not _commit_exists(safe_ref, repo_root):
        raise RuntimeError(f"Git revision {safe_ref!r} could not be resolved.")

    object_spec = f"{safe_ref}:{safe_manifest}"
    exists_proc = _run_git(["cat-file", "-e", object_spec], repo_root)
    if exists_proc.returncode != 0:
        return {}

    show_proc = _run_git(["show", object_spec], repo_root)
    if show_proc.returncode != 0:
        detail = show_proc.stderr.strip() or f"exit code {show_proc.returncode}"
        raise RuntimeError(f"Failed to read {object_spec}: {detail}")

    try:
        parsed = json.loads(show_proc.stdout)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {object_spec}: {exc}") from exc

    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object in {object_spec}, got {type(parsed).__name__}.")

    manifest: dict[str, str] = {}
    for key, value in parsed.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise ValueError(
                f"Manifest entries in {object_spec} must map string keys to string versions."
            )
        manifest[key] = value
    return manifest


def resolve_release_packages_from_git(
    repo_root: Path,
    base_ref: str = "HEAD~1",
    head_ref: str = "HEAD",
    manifest_path: str = DEFAULT_MANIFEST_PATH,
) -> list[str]:
    """Compare manifest versions between base_ref and head_ref for active workspace packages."""
    safe_base = validate_git_ref(base_ref)
    safe_head = validate_git_ref(head_ref)
    safe_manifest = _validate_manifest_relpath(manifest_path)

    head_manifest = load_manifest_at_ref(safe_head, repo_root, safe_manifest)

    if _commit_exists(safe_base, repo_root):
        base_manifest = load_manifest_at_ref(safe_base, repo_root, safe_manifest)
    elif safe_base == f"{safe_head}~1" and _is_unshallow_root_commit(safe_head, repo_root):
        base_manifest = {}
    else:
        raise RuntimeError(
            f"Base git revision {safe_base!r} could not be resolved "
            "(ensure checkout uses fetch-depth >= 2)."
        )

    active_packages = discover_active_packages(repo_root)
    return plan_release_packages(base_manifest, head_manifest, active_packages)


def plan_release_packages_from_paths(
    paths_released: Sequence[str],
    active_packages: Sequence[str],
) -> list[str]:
    """Map released workspace paths (e.g. 'packages/core') to active workspace packages."""
    active_set = set(active_packages)
    selected: set[str] = set()
    for raw_path in paths_released:
        if not isinstance(raw_path, str):
            raise ValueError("paths_released entries must be strings.")
        normalized = _normalize_manifest_key(raw_path)
        if not normalized or "\x00" in normalized or ".." in normalized.split("/"):
            raise ValueError(f"Invalid or unknown released package path: {raw_path!r}")
        pkg_dir = _extract_package_dir(normalized)
        if pkg_dir is None or pkg_dir not in active_set:
            raise ValueError(f"Invalid or unknown released package path: {raw_path!r}")
        selected.add(pkg_dir)

    return [pkg for pkg in active_packages if pkg in selected]


def resolve_release_packages_from_paths(
    paths_released_json: str,
    repo_root: Path,
) -> list[str]:
    """Parse a release-please paths_released JSON array and resolve active workspace packages."""
    cleaned = paths_released_json.strip()
    if not cleaned:
        raise ValueError("paths_released must be a JSON array of workspace package paths.")

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in paths_released: {exc}") from exc

    if not isinstance(parsed, list):
        raise ValueError(f"Expected JSON array in paths_released, got {type(parsed).__name__}.")

    active_packages = discover_active_packages(repo_root)
    return plan_release_packages_from_paths(parsed, active_packages)


def resolve_dispatch_packages(ref: str, requested: str, repo_root: Path) -> list[str]:
    """Resolve a manual release from configured workspace paths and package names."""
    active = discover_active_packages(repo_root)
    config = json.loads((repo_root / "release-please-config.json").read_text(encoding="utf-8"))
    names = {
        package: config["packages"][f"packages/{package}"]["package-name"]
        for package in active
        if f"packages/{package}" in config["packages"]
    }
    if not names:
        raise ValueError("No configured workspace packages to release.")

    if ref.startswith("refs/tags/"):
        tag = ref.removeprefix("refs/tags/")
        if re.fullmatch(r"v[0-9][A-Za-z0-9.+-]*", tag):
            return list(names)
        name, separator, version = tag.rpartition("-v")
        matches = [package for package, configured in names.items() if name == configured]
        if separator and re.fullmatch(r"[0-9][A-Za-z0-9.+-]*", version) and len(matches) == 1:
            return matches
        raise ValueError(f"Unknown or ambiguous release tag: {tag!r}")

    if ref != "refs/heads/main":
        raise ValueError(f"Manual releases require main or a release tag, got {ref!r}.")
    if not requested.strip():
        return list(names)

    selected = list(dict.fromkeys(part.strip() for part in requested.split(",")))
    for package in selected:
        if package not in names:
            raise ValueError(f"Invalid package {package!r}. Expected one of: {', '.join(names)}")
    return selected


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint printing a JSON array of release-impacted workspace packages."""
    parser = argparse.ArgumentParser(
        description=(
            "Select workspace packages from release-please paths_released "
            "or .release-please-manifest.json diffs."
        )
    )
    parser.add_argument("--dispatch-ref", help="Git ref for a manual release.")
    parser.add_argument("--dispatch-packages", default="", help="Optional manual package list.")
    parser.add_argument(
        "--paths-released",
        default=None,
        help="JSON array of released workspace paths from release-please (e.g. '[\"packages/core\"]').",
    )
    parser.add_argument(
        "--base-ref",
        default="HEAD~1",
        help="Base git revision for manifest comparison (default: HEAD~1).",
    )
    parser.add_argument(
        "--head-ref",
        default="HEAD",
        help="Head git revision for manifest comparison (default: HEAD).",
    )
    parser.add_argument(
        "--manifest-path",
        default=DEFAULT_MANIFEST_PATH,
        help="Repository-relative path to the release-please manifest file.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path("."),
        help="Path to the repository root directory (default: current directory).",
    )
    args = parser.parse_args(argv)

    repo_root = args.repo_root.resolve()
    if args.dispatch_ref is not None:
        packages = resolve_dispatch_packages(args.dispatch_ref, args.dispatch_packages, repo_root)
    elif args.paths_released is not None:
        packages = resolve_release_packages_from_paths(
            paths_released_json=args.paths_released,
            repo_root=repo_root,
        )
    else:
        packages = resolve_release_packages_from_git(
            repo_root=repo_root,
            base_ref=args.base_ref,
            head_ref=args.head_ref,
            manifest_path=args.manifest_path,
        )
    print(json.dumps(packages))
    return 0


if __name__ == "__main__":
    sys.exit(main())
