#!/usr/bin/env python3
"""Validate changelogs and release notes for UTF-8 cleanliness and valid compare links."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Collection, Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
REPLACEMENT_CHAR = "\ufffd"

# Pre-existing historical untagged base versions on non-core packages from the pre-2.0.0 transition.
# Core (`packages/core`) is never exempted, and any future release of any package must reference
# an existing git tag as its compare base.
LEGACY_UNTAGGED_BASE_TAGS: frozenset[str] = frozenset(
    {
        "apache-airflow-providers-imednet-v1.2.0",
        "imednet-plugins-sinks-v1.1.0",
        "imednet-tui-v1.0.0",
        "imednet-workflows-v1.2.0",
    }
)

_COMPARE_LINK_RE = re.compile(r"https://github\.com/[^/\s]+/[^/\s]+/compare/([^\s)\]]+)")
_SEMVER_TAG_RE = re.compile(
    r"^(?P<pkg>[A-Za-z0-9._-]+)-v(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)$"
)
_SECTION_HEADING_RE = re.compile(r"^##\s+\[?v?(?P<version>\d+\.\d+\.\d+)\]?", re.MULTILINE)


def _parse_semver_tag(tag: str) -> tuple[str, tuple[int, int, int]] | None:
    match = _SEMVER_TAG_RE.fullmatch(tag.strip())
    if match is None:
        return None
    return (
        match.group("pkg"),
        (int(match.group("major")), int(match.group("minor")), int(match.group("patch"))),
    )


def extract_latest_changelog_section(text: str) -> str:
    """Return the topmost version section of a Release Please CHANGELOG.md."""
    matches = list(_SECTION_HEADING_RE.finditer(text))
    if not matches:
        return ""
    start = matches[0].start()
    end = matches[1].start() if len(matches) > 1 else len(text)
    return text[start:end].strip()


def extract_version_changelog_section(text: str, version: str) -> str:
    """Return the CHANGELOG.md section matching *version* (without leading 'v')."""
    target = version.lstrip("v")
    matches = list(_SECTION_HEADING_RE.finditer(text))
    for idx, match in enumerate(matches):
        if match.group("version") == target:
            start = match.start()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
            return text[start:end].strip()
    return ""


def get_git_tags(repo_root: Path = REPO_ROOT) -> set[str]:
    """Return all git tag names in *repo_root*."""
    proc = subprocess.run(
        ["git", "tag", "-l"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}


def check_replacement_chars(text: str, label: str) -> list[str]:
    """Return errors for every line in *text* containing U+FFFD replacement characters."""
    errors: list[str] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if REPLACEMENT_CHAR in line:
            errors.append(f"{label}:{lineno}: Unicode replacement character U+FFFD found.")
    return errors


def validate_compare_links(
    text: str,
    label: str,
    existing_tags: Collection[str],
    *,
    expected_unreleased_head: str | None = None,
    legacy_exempt_base_tags: Collection[str] = (),
) -> list[str]:
    """Validate GitHub compare links (`compare/<base>...<head>`) in *text* against *existing_tags*."""
    errors: list[str] = []
    tags_set = set(existing_tags)
    exempt_bases = set(legacy_exempt_base_tags)

    for lineno, line in enumerate(text.splitlines(), 1):
        for match in _COMPARE_LINK_RE.finditer(line):
            spec = match.group(1)
            if "..." not in spec:
                errors.append(f"{label}:{lineno}: Malformed compare link spec {spec!r}.")
                continue
            base_tag, head_tag = spec.split("...", 1)
            if base_tag not in tags_set and base_tag not in exempt_bases:
                errors.append(
                    f"{label}:{lineno}: Compare base tag {base_tag!r} does not exist in git history."
                )

            if head_tag not in tags_set:
                parsed_base = _parse_semver_tag(base_tag)
                parsed_head = _parse_semver_tag(head_tag)
                allowed_unreleased = (
                    expected_unreleased_head is not None
                    and head_tag == expected_unreleased_head
                    and parsed_head is not None
                    and (parsed_base is None or parsed_head[1] > parsed_base[1])
                )
                if not allowed_unreleased:
                    errors.append(
                        f"{label}:{lineno}: Compare head tag {head_tag!r} does not exist in git history."
                    )
    return errors


def validate_repository_release_notes(
    repo_root: Path = REPO_ROOT,
    *,
    existing_tags: Collection[str] | None = None,
    require_head_tag: bool = False,
) -> list[str]:
    """Validate root/package changelogs and checked-in release notes in *repo_root*."""
    root = repo_root.resolve()
    errors: list[str] = []

    tags = set(existing_tags) if existing_tags is not None else get_git_tags(root)

    # 1. Zero U+FFFD replacement characters across all changelogs and release-note files.
    files_to_scan: list[Path] = []
    root_changelog = root / "CHANGELOG.md"
    if root_changelog.is_file():
        files_to_scan.append(root_changelog)
    files_to_scan.extend(sorted(root.glob("packages/*/CHANGELOG.md")))
    release_notes_dir = root / ".github" / "release-notes"
    if release_notes_dir.is_dir():
        files_to_scan.extend(sorted(release_notes_dir.glob("*.md")))

    for path in files_to_scan:
        rel = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8")
        errors.extend(check_replacement_chars(text, rel))

    # 2. Validate compare links in the latest section of each configured package changelog.
    config_path = root / "release-please-config.json"
    manifest_path = root / ".release-please-manifest.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    for pkg_path, pkg_cfg in config.get("packages", {}).items():
        changelog_rel = pkg_cfg.get("changelog-path", "CHANGELOG.md")
        changelog_path = root / pkg_path / changelog_rel
        if not changelog_path.is_file():
            errors.append(f"{pkg_path}/{changelog_rel}: Missing package changelog.")
            continue

        rel = changelog_path.relative_to(root).as_posix()
        latest_section = extract_latest_changelog_section(
            changelog_path.read_text(encoding="utf-8")
        )
        if not latest_section:
            continue

        pkg_name = str(pkg_cfg["package-name"])
        manifest_ver = str(manifest.get(pkg_path, ""))
        expected_head = (
            None if require_head_tag or not manifest_ver else f"{pkg_name}-v{manifest_ver}"
        )
        exempt_bases: Collection[str] = (
            () if pkg_path == "packages/core" else LEGACY_UNTAGGED_BASE_TAGS
        )

        errors.extend(
            validate_compare_links(
                latest_section,
                rel,
                tags,
                expected_unreleased_head=expected_head,
                legacy_exempt_base_tags=exempt_bases,
            )
        )

    return errors


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Validate changelogs and release notes for UTF-8 cleanliness and compare links."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root directory (defaults to parent of scripts/).",
    )
    parser.add_argument(
        "--require-head-tag",
        action="store_true",
        help="Require the latest compare-link head tag to already exist in git history.",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    args = parse_args(argv)
    errors = validate_repository_release_notes(
        args.repo_root,
        require_head_tag=args.require_head_tag,
    )
    if errors:
        for err in errors:
            print(f"Error: {err}", file=sys.stderr)
        print(f"Release notes validation failed with {len(errors)} error(s).", file=sys.stderr)
        return 1
    print("Release notes validation passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
