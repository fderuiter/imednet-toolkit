"""Tests for scripts/pypi_status.py. No network access."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from scripts import pypi_status

pytestmark = pytest.mark.unit

CORE_INFO = {
    "version": "2.1.0",
    "provides_extra": ["cli", "export", "tui"],
    "requires_dist": [
        "httpx>=0.28",
        "pandas>=2; extra == 'export'",
        'imednet_workflows; extra == "export"',
        "imednet-tui; extra == 'tui'",
        "pygments; extra == 'cli'",
    ],
}


def _fetch(name: str) -> dict[str, object] | None:
    return CORE_INFO if name == "imednet" else None


def test_build_status_leaves_out_extras_that_need_absent_packages() -> None:
    """An extra whose dependency is not on PyPI is not installable."""
    status = pypi_status.build_status(["imednet", "imednet-tui", "imednet-workflows"], _fetch)
    assert status == {
        "imednet": {"version": "2.1.0", "extras": ["cli"]},
        "imednet-tui": None,
        "imednet-workflows": None,
    }


def test_main_writes_then_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--write saves the status. A later check fails once PyPI changes."""
    path = tmp_path / "pypi_status.json"
    monkeypatch.setattr(pypi_status, "ROOT", tmp_path)
    monkeypatch.setattr(pypi_status, "STATUS_PATH", path)
    monkeypatch.setattr(pypi_status, "workspace_packages", lambda: ["imednet"])
    monkeypatch.setattr(
        pypi_status, "build_status", lambda names: {"imednet": {"version": "1", "extras": []}}
    )
    assert pypi_status.main(["--write"]) == 0
    assert json.loads(path.read_text()) == {"imednet": {"version": "1", "extras": []}}
    assert pypi_status.main([]) == 0
    monkeypatch.setattr(pypi_status, "build_status", lambda names: {"imednet": None})
    assert pypi_status.main([]) == 1
    assert "--write" in capsys.readouterr().out


def test_status_file_lists_every_package() -> None:
    """The committed file covers the whole workspace."""
    status = json.loads(pypi_status.STATUS_PATH.read_text(encoding="utf-8"))
    assert sorted(status) == pypi_status.workspace_packages()
