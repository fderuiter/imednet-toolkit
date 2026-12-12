"""Workspace contract tests for PEP 561 typing markers and classifiers."""

from __future__ import annotations

import tomllib
from pathlib import Path


def test_all_five_packages_ship_pep561_py_typed_and_typed_classifier() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    expected_packages = [
        ("core", "imednet"),
        ("plugins-workflows", "imednet_workflows"),
        ("plugins-sinks", "imednet_sinks"),
        ("plugins-tui", "imednet_tui"),
        ("providers-airflow", "apache_airflow_providers_imednet"),
    ]
    for dist_dir, pkg_name in expected_packages:
        pkg_root = repo_root / "packages" / dist_dir
        py_typed = pkg_root / "src" / pkg_name / "py.typed"
        assert py_typed.is_file(), f"Missing PEP 561 marker: {py_typed}"
        pyproject_data = tomllib.loads((pkg_root / "pyproject.toml").read_text(encoding="utf-8"))
        classifiers = pyproject_data["project"].get("classifiers", [])
        assert "Typing :: Typed" in classifiers, f"Missing Typing :: Typed in {dist_dir}"
