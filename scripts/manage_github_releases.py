#!/usr/bin/env python3
"""Enforce core Latest GitHub Release badge and prepend checked-in migration notes."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.validate_release_notes import (
    check_replacement_chars,
    extract_version_changelog_section,
    get_git_tags,
    validate_compare_links,
)

CORE_PACKAGE_PATH = "packages/core"
CORE_TAG_RE = re.compile(r"^imednet-v(\d+)\.(\d+)\.(\d+)$")


def parse_core_tag_version(tag: str) -> tuple[int, int, int] | None:
    """Return the (major, minor, patch) tuple if *tag* is a stable core `imednet-vX.Y.Z` tag."""
    match = CORE_TAG_RE.fullmatch(tag.strip())
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _run_gh(args: Sequence[str]) -> str:
    proc = subprocess.run(
        ["gh", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"gh {' '.join(args)} failed (exit {proc.returncode}): {proc.stderr.strip()}"
        )
    return proc.stdout


def list_github_releases(repo: str, *, limit: int = 100) -> list[dict[str, Any]]:
    """List recent GitHub Releases via `gh release list`."""
    raw = _run_gh(
        [
            "release",
            "list",
            "--repo",
            repo,
            "--limit",
            str(limit),
            "--json",
            "tagName,isLatest,isDraft,isPrerelease",
        ]
    )
    data = json.loads(raw or "[]")
    if not isinstance(data, list):
        raise RuntimeError(f"Expected JSON list from gh release list, got: {type(data).__name__}")
    return [entry for entry in data if isinstance(entry, dict)]


def get_release_body(repo: str, tag: str) -> str:
    """Fetch the Markdown body of a GitHub Release."""
    raw = _run_gh(["release", "view", tag, "--repo", repo, "--json", "body"])
    data = json.loads(raw or "{}")
    if not isinstance(data, dict):
        return ""
    return str(data.get("body") or "")


def edit_release(
    repo: str,
    tag: str,
    *,
    latest: bool | None = None,
    notes: str | None = None,
    dry_run: bool = False,
) -> None:
    """Edit a GitHub Release's Latest flag and/or notes body via `gh release edit`."""
    cmd: list[str] = ["release", "edit", tag, "--repo", repo]
    if latest is True:
        cmd.append("--latest")
    elif latest is False:
        cmd.append("--latest=false")

    if notes is None:
        if dry_run:
            print(f"[dry-run] gh {' '.join(cmd)}")
            return
        _run_gh(cmd)
        return

    errors = check_replacement_chars(notes, f"release:{tag}")
    if errors:
        raise ValueError("\n".join(errors))

    if dry_run:
        print(f"[dry-run] gh {' '.join(cmd)} --notes-file <tempfile> ({len(notes)} chars)")
        return

    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md", delete=True) as tmp:
        tmp.write(notes)
        tmp.flush()
        _run_gh([*cmd, "--notes-file", tmp.name])


def select_latest_core_tag(
    releases: Sequence[Mapping[str, Any]],
    *,
    released_core_tag: str | None = None,
) -> str | None:
    """Return the highest-SemVer stable core `imednet-vX.Y.Z` tag."""
    candidates: list[tuple[tuple[int, int, int], str]] = []
    if released_core_tag:
        parsed = parse_core_tag_version(released_core_tag)
        if parsed is not None:
            candidates.append((parsed, released_core_tag))

    for rel in releases:
        if rel.get("isDraft") or rel.get("isPrerelease"):
            continue
        tag = str(rel.get("tagName") or "").strip()
        parsed = parse_core_tag_version(tag)
        if parsed is not None:
            candidates.append((parsed, tag))

    if not candidates:
        return None
    return max(candidates, key=lambda item: item[0])[1]


def prepend_migration_notes(existing_body: str, migration_notes: str) -> str:
    """Prepend *migration_notes* to *existing_body* idempotently."""
    note_clean = migration_notes.strip()
    body_clean = existing_body.strip()
    if not note_clean:
        return body_clean

    first_line = note_clean.splitlines()[0].strip()
    if first_line and first_line in body_clean:
        return body_clean

    if not body_clean:
        return note_clean
    return f"{note_clean}\n\n{body_clean}"


def extract_released_tags(
    paths_released: Sequence[str],
    release_outputs: Mapping[str, Any],
) -> dict[str, str]:
    """Map each released workspace path to its Release Please tag name."""
    released: dict[str, str] = {}
    for path in paths_released:
        tag_key = "tag_name" if path == "." else f"{path}--tag_name"
        tag = str(release_outputs.get(tag_key) or "").strip()
        if tag:
            released[path] = tag
    return released


def enforce_post_release_metadata(
    *,
    repo: str,
    paths_released: Sequence[str],
    release_outputs: Mapping[str, Any],
    notes_dir: Path,
    dry_run: bool = False,
) -> str | None:
    """Enforce core Latest badge and prepend optional migration notes after Release Please."""
    released_tags = extract_released_tags(paths_released, release_outputs)
    released_core_tag = released_tags.get(CORE_PACKAGE_PATH)
    releases = list_github_releases(repo)

    target_core_tag = select_latest_core_tag(releases, released_core_tag=released_core_tag)

    # 1. If core was released and a checked-in migration note file exists, prepend it idempotently.
    if released_core_tag:
        note_path = notes_dir / f"{released_core_tag}.md"
        if note_path.is_file():
            migration_notes = note_path.read_text(encoding="utf-8")
            current_body = get_release_body(repo, released_core_tag)
            updated_body = prepend_migration_notes(current_body, migration_notes)
            if updated_body != current_body.strip():
                edit_release(repo, released_core_tag, notes=updated_body, dry_run=dry_run)

    # 2. Mark newly released non-core releases and any currently-latest non-core release as non-latest.
    non_latest_tags: list[str] = []
    for pkg_path, tag in released_tags.items():
        if pkg_path != CORE_PACKAGE_PATH and tag not in non_latest_tags:
            non_latest_tags.append(tag)

    for rel in releases:
        tag = str(rel.get("tagName") or "").strip()
        if rel.get("isLatest") and tag and tag != target_core_tag and tag not in non_latest_tags:
            non_latest_tags.append(tag)

    for tag in non_latest_tags:
        edit_release(repo, tag, latest=False, dry_run=dry_run)

    # 3. Pin the newest stable core `imednet-vX.Y.Z` release as Latest.
    if target_core_tag:
        edit_release(repo, target_core_tag, latest=True, dry_run=dry_run)

    return target_core_tag


def sync_core_release_from_changelog(
    *,
    repo: str,
    tag: str,
    repo_root: Path = REPO_ROOT,
    dry_run: bool = False,
) -> str:
    """Sync a core GitHub Release body from packages/core/CHANGELOG.md and pin Latest."""
    parsed = parse_core_tag_version(tag)
    if parsed is None:
        raise ValueError(f"Expected core release tag 'imednet-vX.Y.Z', got: {tag!r}")

    version = ".".join(str(part) for part in parsed)
    changelog_path = repo_root / "packages" / "core" / "CHANGELOG.md"
    section = extract_version_changelog_section(
        changelog_path.read_text(encoding="utf-8"),
        version,
    )
    if not section:
        raise ValueError(f"Version {version} not found in {changelog_path}")

    errors = check_replacement_chars(section, f"{changelog_path.name}:{version}")
    tags = get_git_tags(repo_root)
    if tags:
        errors.extend(validate_compare_links(section, f"{changelog_path.name}:{version}", tags))
    if errors:
        raise ValueError("\n".join(errors))

    releases = list_github_releases(repo)
    target_core_tag = select_latest_core_tag(releases, released_core_tag=tag)

    for rel in releases:
        rel_tag = str(rel.get("tagName") or "").strip()
        if rel.get("isLatest") and rel_tag and rel_tag != target_core_tag:
            edit_release(repo, rel_tag, latest=False, dry_run=dry_run)

    edit_release(
        repo,
        tag,
        latest=(tag == target_core_tag),
        notes=section,
        dry_run=dry_run,
    )
    if target_core_tag and target_core_tag != tag:
        edit_release(repo, target_core_tag, latest=True, dry_run=dry_run)

    return section


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Enforce core Latest GitHub Release badge and manage migration notes."
    )
    parser.add_argument(
        "--repo",
        required=True,
        help="GitHub repository in 'owner/repo' format.",
    )
    parser.add_argument(
        "--paths-released",
        default="[]",
        help="JSON array of released workspace paths from release-please.",
    )
    parser.add_argument(
        "--release-outputs",
        default="{}",
        help="JSON object of release-please step outputs.",
    )
    parser.add_argument(
        "--notes-dir",
        type=Path,
        default=REPO_ROOT / ".github" / "release-notes",
        help="Directory containing optional '<tag>.md' migration notes.",
    )
    parser.add_argument(
        "--sync-release",
        default="",
        help="Optional core tag (e.g. imednet-v2.0.0) to sync from packages/core/CHANGELOG.md.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root directory.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned gh release edit commands without mutating GitHub Releases.",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    args = parse_args(argv)
    try:
        if args.sync_release:
            sync_core_release_from_changelog(
                repo=args.repo,
                tag=args.sync_release,
                repo_root=args.repo_root,
                dry_run=args.dry_run,
            )
            print(f"Synced core release {args.sync_release} and enforced Latest badge.")
            return 0

        paths = json.loads(args.paths_released or "[]")
        outputs = json.loads(args.release_outputs or "{}")
        if not isinstance(paths, list) or not isinstance(outputs, dict):
            raise ValueError(
                "--paths-released must be a JSON list and --release-outputs a JSON object."
            )

        target_core = enforce_post_release_metadata(
            repo=args.repo,
            paths_released=[str(p) for p in paths],
            release_outputs=outputs,
            notes_dir=args.notes_dir,
            dry_run=args.dry_run,
        )
        print(f"Enforced Latest release badge for core tag: {target_core or '<none>'}")
        return 0
    except (ValueError, RuntimeError, json.JSONDecodeError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
