"""Unit tests for scripts/lint_readme.py."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "lint_readme.py"
_SPEC = importlib.util.spec_from_file_location("lint_readme", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
lint_readme = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(lint_readme)


def _seed_minimal_repo(tmp_path: Path, readme_text: str) -> Path:
    (tmp_path / ".github").mkdir(parents=True, exist_ok=True)
    (tmp_path / "docs" / "assets").mkdir(parents=True, exist_ok=True)
    (tmp_path / "docs" / "assets" / "hero.svg").write_text("<svg></svg>\n", encoding="utf-8")
    (tmp_path / "README.md").write_text(readme_text, encoding="utf-8")
    (tmp_path / "CONTRIBUTING.md").write_text("# Contributing\n\nPlain prose.\n", encoding="utf-8")
    (tmp_path / ".github" / "SECURITY.md").write_text(
        "# Security Policy\n\n"
        "Report issues privately via https://github.com/example/repo/security/advisories/new.\n",
        encoding="utf-8",
    )
    return tmp_path


def test_lint_repository_passes_on_live_repo() -> None:
    """The real repository README, governance docs, and SVG assets pass lint_readme."""
    assert lint_readme.lint_repository() == []


def test_lint_detects_dashes_banned_words_emoji_fragments_and_assets(tmp_path: Path) -> None:
    """All forbidden editorial patterns and broken asset references are reported."""
    bad_readme = (
        "# \u26a1 Overview\n\n"
        "This seamless toolkit \u2014 built for Python 3.11\u20133.13 &mdash; helps you leverage APIs.\n\n"
        '<picture><source srcset="docs/assets/missing.png">'
        '<img src="docs/assets/hero.svg#gh-dark-mode-only"></picture>\n'
    )
    root = _seed_minimal_repo(tmp_path, bad_readme)
    (root / "docs" / "assets" / "bad.svg").write_text(
        "<svg><text>Bad \u2014 dash</text></svg>\n",
        encoding="utf-8",
    )

    errors = lint_readme.lint_repository(root)
    joined = "\n".join(errors)

    assert "Heading must not start with an emoji" in joined
    assert "Banned AI phrasing 'seamless'" in joined
    assert "Forbidden em dash (U+2014)" in joined
    assert "Forbidden en dash (U+2013)" in joined
    assert "Forbidden HTML entity '&mdash;'" in joined
    assert "Banned verb phrasing 'you leverage'" in joined
    assert "Deprecated #gh-dark-mode-only" in joined
    assert "missing non-empty alt text" in joined
    assert "Missing local asset referenced by srcset='docs/assets/missing.png'" in joined
    assert "docs/assets/bad.svg:1: Forbidden em dash" in joined


def test_lint_requires_https_reporting_url_in_security_policy(tmp_path: Path) -> None:
    """SECURITY.md must include at least one https:// reporting URL."""
    root = _seed_minimal_repo(tmp_path, "# Overview\n\nPlain prose.\n")
    (root / ".github" / "SECURITY.md").write_text(
        "# Security Policy\n\nReport issues privately via Security -> Advisories.\n",
        encoding="utf-8",
    )

    errors = lint_readme.lint_repository(root)
    joined = "\n".join(errors)

    assert (
        ".github/SECURITY.md: Security policy must include at least one https:// reporting URL."
        in joined
    )
