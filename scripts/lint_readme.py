#!/usr/bin/env python3
"""Editorial humanization and asset integrity linter for README and governance docs.

Checks:
1. Zero U+2014 (em dash), U+2013 (en dash), or ``&mdash;`` in ``README.md``,
   ``CONTRIBUTING.md``, ``.github/SECURITY.md``, and ``docs/assets/*.svg``.
2. Zero banned AI vocabulary in Markdown prose.
3. No Markdown headings starting with emoji characters.
4. No deprecated ``#gh-dark-mode-only`` or ``#gh-light-mode-only`` URL fragments.
5. Every ``<img>`` tag has non-empty ``alt`` text and all local ``src`` / ``srcset``
   asset references resolve to existing files on disk.
6. ``.github/SECURITY.md`` includes at least one ``https://`` reporting URL.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence
from html.parser import HTMLParser
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

DEFAULT_PROSE_FILES: tuple[str, ...] = (
    "README.md",
    "CONTRIBUTING.md",
    ".github/SECURITY.md",
)

_SECURITY_POLICY_PATH = ".github/SECURITY.md"

BANNED_AI_WORDS: tuple[str, ...] = (
    "delve",
    "seamless",
    "seamlessly",
    "elevate",
    "unlock",
    "empower",
    "supercharge",
    "revolutionize",
    "game-changer",
    "cutting-edge",
    "robust",
    "comprehensive",
    "streamline",
    "streamlined",
    "foster",
    "holistic",
    "harness",
    "pivotal",
    "testament",
    "landscape",
    "realm",
    "embark",
    "effortless",
    "effortlessly",
    "next-generation",
    "blazing-fast",
)

# Match standalone words (not hyphenated compounds like "fuzz-harness").
_BANNED_WORD_RE = re.compile(
    r"(?<![A-Za-z0-9-])(" + "|".join(re.escape(w) for w in BANNED_AI_WORDS) + r")(?![A-Za-z0-9-])",
    re.IGNORECASE,
)

# Detect "leverage" used as a verb (inflected forms or infinitive/modal/imperative forms).
_LEVERAGE_VERB_RE = re.compile(
    r"(?<![A-Za-z0-9-])"
    r"(?:leveraging|leveraged|leverages|"
    r"(?:to|can|could|may|might|must|shall|should|will|would|we|you|they|developers|teams|users|also|and|or)\s+leverage)"
    r"(?![A-Za-z0-9-])",
    re.IGNORECASE,
)

_MD_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
_MD_HEADING_RE = re.compile(r"^\s*#{1,6}\s+(.*)$")
_INLINE_CODE_RE = re.compile(r"`[^`]*`")
_URL_RE = re.compile(r"https?://\S+")
_HTTPS_URL_RE = re.compile(r"https://[^\s)>\"']+")
_DEPRECATED_GH_FRAGMENT_RE = re.compile(r"#gh-(?:dark|light)-mode-only\b", re.IGNORECASE)

# Common Unicode emoji ranges (symbols, pictographs, dingbats, variation selectors).
_LEADING_EMOJI_RE = re.compile(
    r"^[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U00002300-\U000023FF\u26A1\uFE0F]"
)


class _AssetTagCollector(HTMLParser):
    """Collect ``<img>`` and ``<source>`` attributes from Markdown/HTML documents."""

    def __init__(self) -> None:
        super().__init__()
        self.img_tags: list[tuple[int, dict[str, str | None]]] = []
        self.source_tags: list[tuple[int, dict[str, str | None]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        line, _ = self.getpos()
        attr_map = {k.lower(): v for k, v in attrs}
        if tag.lower() == "img":
            self.img_tags.append((line, attr_map))
        elif tag.lower() == "source":
            self.source_tags.append((line, attr_map))


def _check_typographic_dashes(path: Path, root: Path) -> list[str]:
    """Return errors for any U+2014, U+2013, or &mdash; found in *path*."""
    errors: list[str] = []
    rel = path.relative_to(root).as_posix()
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if "\u2014" in line:
            errors.append(f"{rel}:{lineno}: Forbidden em dash (U+2014) found.")
        if "\u2013" in line:
            errors.append(f"{rel}:{lineno}: Forbidden en dash (U+2013) found.")
        if "&mdash;" in line.lower():
            errors.append(f"{rel}:{lineno}: Forbidden HTML entity '&mdash;' found.")
    return errors


def _check_markdown_prose_and_structure(path: Path, root: Path) -> list[str]:
    """Validate prose vocabulary, headings, theme fragments, and HTML image tags."""
    errors: list[str] = []
    rel = path.relative_to(root).as_posix()
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()

    in_fence = False
    for lineno, line in enumerate(lines, 1):
        if _MD_FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue

        if _DEPRECATED_GH_FRAGMENT_RE.search(line):
            errors.append(
                f"{rel}:{lineno}: Deprecated #gh-dark-mode-only / #gh-light-mode-only fragment found."
            )

        heading_match = _MD_HEADING_RE.match(line)
        if heading_match:
            heading_text = heading_match.group(1).strip()
            if _LEADING_EMOJI_RE.match(heading_text):
                errors.append(
                    f"{rel}:{lineno}: Heading must not start with an emoji: {heading_text!r}"
                )

        scrubbed = _URL_RE.sub("", _INLINE_CODE_RE.sub("", line))
        for match in _BANNED_WORD_RE.finditer(scrubbed):
            errors.append(f"{rel}:{lineno}: Banned AI phrasing '{match.group(1)}' found in prose.")
        for match in _LEVERAGE_VERB_RE.finditer(scrubbed):
            errors.append(
                f"{rel}:{lineno}: Banned verb phrasing '{match.group(0)}' found in prose."
            )

    collector = _AssetTagCollector()
    collector.feed(text)

    for lineno, attrs in collector.img_tags:
        alt_text = (attrs.get("alt") or "").strip()
        if not alt_text:
            errors.append(f"{rel}:{lineno}: <img> tag is missing non-empty alt text.")
        src = (attrs.get("src") or "").strip()
        if src and not src.startswith(("http://", "https://", "data:")):
            target = (path.parent / src.split("#", 1)[0].split("?", 1)[0]).resolve()
            if not target.is_file():
                errors.append(f"{rel}:{lineno}: Missing local image referenced by src='{src}'.")

    for lineno, attrs in collector.source_tags:
        srcset = (attrs.get("srcset") or "").strip()
        if not srcset:
            continue
        for candidate in srcset.split(","):
            url_part = candidate.strip().split()[0] if candidate.strip() else ""
            if url_part and not url_part.startswith(("http://", "https://", "data:")):
                target = (path.parent / url_part.split("#", 1)[0].split("?", 1)[0]).resolve()
                if not target.is_file():
                    errors.append(
                        f"{rel}:{lineno}: Missing local asset referenced by srcset='{url_part}'."
                    )

    return errors


def _check_security_policy_reporting_url(path: Path, root: Path) -> list[str]:
    """Return an error if the security policy omits all ``https://`` reporting URLs."""
    rel = path.relative_to(root).as_posix()
    text = path.read_text(encoding="utf-8")
    if not _HTTPS_URL_RE.search(text):
        return [f"{rel}: Security policy must include at least one https:// reporting URL."]
    return []


def lint_repository(repo_root: Path | None = None) -> list[str]:
    """Run all README humanization and asset integrity checks on *repo_root*."""
    root = (repo_root or REPO_ROOT).resolve()
    errors: list[str] = []

    for rel_path in DEFAULT_PROSE_FILES:
        file_path = root / rel_path
        if not file_path.is_file():
            errors.append(f"{rel_path}: Required documentation file is missing.")
            continue
        errors.extend(_check_typographic_dashes(file_path, root))
        errors.extend(_check_markdown_prose_and_structure(file_path, root))
        if rel_path == _SECURITY_POLICY_PATH:
            errors.extend(_check_security_policy_reporting_url(file_path, root))

    assets_dir = root / "docs" / "assets"
    if assets_dir.is_dir():
        for svg_path in sorted(assets_dir.glob("*.svg")):
            errors.extend(_check_typographic_dashes(svg_path, root))

    return errors


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Lint README.md, governance docs, and SVG assets for humanization and integrity."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root directory (defaults to parent of scripts/).",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> None:
    """CLI entry point."""
    args = parse_args(argv)
    errors = lint_repository(args.repo_root)
    if errors:
        for err in errors:
            print(f"Error: {err}")
        print(f"README lint failed with {len(errors)} error(s).")
        sys.exit(1)
    print("README humanization and asset integrity lint passed.")


if __name__ == "__main__":
    main()
