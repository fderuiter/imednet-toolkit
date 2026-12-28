#!/usr/bin/env python3
"""Compare docs/pypi_status.json with what PyPI really offers.

The file is the one record of which packages, versions and extras a user can install from
PyPI. ``scripts/validate_docs.py`` checks every documented install command against it without
network access. Git tags cannot be used for this, because a tag can exist without an upload.

Usage:
    python scripts/pypi_status.py           # exit 1 when the file is out of date
    python scripts/pypi_status.py --write   # update the file
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
STATUS_PATH = ROOT / "docs" / "pypi_status.json"
_REQUIREMENT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*")
_EXTRA_MARKER_RE = re.compile(r"""extra\s*==\s*['"]([^'"]+)['"]""")

Status = dict[str, dict[str, Any] | None]


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def fetch_project(name: str) -> dict[str, Any] | None:
    """Return PyPI's ``info`` for the latest release, or None when the project is absent."""
    request = urllib.request.Request(  # noqa: S310  # Fixed https URL
        f"https://pypi.org/pypi/{name}/json", headers={"User-Agent": "imednet-toolkit-docs"}
    )
    try:
        # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected  # Fixed https host
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            info: dict[str, Any] = json.load(response)["info"]
            return info
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def workspace_packages(root: Path = ROOT) -> list[str]:
    """Return the distribution name of every package in this repository."""
    return sorted(
        _normalize(tomllib.loads(path.read_text(encoding="utf-8"))["project"]["name"])
        for path in (root / "packages").glob("*/pyproject.toml")
    )


def build_status(
    names: Sequence[str], fetch: Callable[[str], dict[str, Any] | None] = fetch_project
) -> Status:
    """Describe what can be installed. An extra that needs an absent package is left out.

    pip does not fail on such an extra. It silently installs an old release that lacks it.
    """
    projects = {name: fetch(name) for name in names}
    absent = {name for name, info in projects.items() if info is None}
    status: Status = {}
    for name, info in projects.items():
        if info is None:
            status[name] = None
            continue
        broken: set[str] = set()
        for requirement in info.get("requires_dist") or []:
            match = _REQUIREMENT_NAME_RE.match(requirement)
            if match and _normalize(match.group()) in absent:
                broken.update(_EXTRA_MARKER_RE.findall(requirement))
        extras = {_normalize(extra) for extra in info.get("provides_extra") or []}
        status[name] = {"version": info["version"], "extras": sorted(extras - broken)}
    return status


def main(argv: Sequence[str] | None = None) -> int:
    """Check the status file against PyPI, or rewrite it."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--write", action="store_true", help="Update the file.")
    args = parser.parse_args(argv)
    current = build_status(workspace_packages())
    text = json.dumps(current, indent=2) + "\n"
    if args.write:
        STATUS_PATH.write_text(text, encoding="utf-8")
        print(f"Wrote {STATUS_PATH.relative_to(ROOT)}")
        return 0
    if json.loads(STATUS_PATH.read_text(encoding="utf-8")) != current:
        print(
            "docs/pypi_status.json no longer matches PyPI. Run "
            "'python scripts/pypi_status.py --write', then update install.rst and validation.rst in "
            "docs/how-to.\n"
            f"PyPI now offers:\n{text}"
        )
        return 1
    print("docs/pypi_status.json matches PyPI.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
