"""Compute impacted monorepo packages and AST-routed test targets."""

from __future__ import annotations

import argparse
import ast
import glob
import json
import os
import re
import sys
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

_QUALITY_IGNORED_PREFIXES = ("docs/", ".agents/")
_IGNORED_PREFIXES = (*_QUALITY_IGNORED_PREFIXES, "examples/")
_DOCS_IMPACTING_PREFIXES = (
    "docs/",
    "examples/",
    ".github/ISSUE_TEMPLATE/",
    "tests/unit/docs_accessibility/",
)
_DOCS_IMPACTING_PACKAGE_FILES = frozenset(
    {
        "README.md",
        "CHANGELOG.md",
        "pyproject.toml",
    }
)
_DOCS_IMPACTING_FILES = frozenset(
    {
        "README.md",
        "CHANGELOG.md",
        "CONTRIBUTING.md",
        "CODE_OF_CONDUCT.md",
        "AGENTS.md",
        ".release-please-manifest.json",
        "release-please-config.json",
        "imednet.postman_collection.json",
        "build-constraints.txt",
        ".github/PULL_REQUEST_TEMPLATE.md",
        "scripts/build_docs.py",
        "scripts/generate_rest_reference.py",
        "scripts/typecheck_docs.py",
        "scripts/validate_diagrams.py",
        "scripts/validate_docs.py",
        "scripts/validate_showcases.py",
        "scripts/verify_pyodide_tutorials.py",
        "tests/unit/test_docs_accessibility.py",
        "pyproject.toml",
        "uv.lock",
        ".github/workflows/ci.yml",
        ".github/workflows/main-assurance.yml",
    }
)
_SHARED_TEST_PREFIXES = ("tests/fixtures/", "tests/utils/", "tests/typing/")
_SHARED_TEST_FILES = frozenset({"tests/__init__.py", "tests/conftest.py"})

WORKSPACE_CONTRACT_TESTS: tuple[str, ...] = (
    "tests/unit/architecture/test_architecture.py",
    "tests/unit/test_pyproject_metadata.py",
    "tests/unit/test_workspace_dependency_ranges.py",
    "tests/unit/test_workspace_pep561_contracts.py",
)
_WORKSPACE_CONTRACT_TEST_SET: frozenset[str] = frozenset(WORKSPACE_CONTRACT_TESTS)

PACKAGE_COVERAGE_TARGETS: dict[str, str] = {
    "core": "imednet",
    "plugins-workflows": "imednet_workflows",
    "providers-airflow": "apache_airflow_providers_imednet",
    "plugins-sinks": "imednet_sinks",
    "plugins-tui": "imednet_tui",
}

_PACKAGE_DIR_TO_NAME: dict[str, str] = {
    "core": "imednet",
    "plugins-workflows": "imednet-workflows",
    "providers-airflow": "apache-airflow-providers-imednet",
    "plugins-sinks": "imednet-plugins-sinks",
    "plugins-tui": "imednet-tui",
}

# Order matters: more specific dotted prefixes must appear before top-level names.
IMPORT_PREFIX_TO_PACKAGE: tuple[tuple[str, str], ...] = (
    ("airflow.providers.imednet", "providers-airflow"),
    ("apache_airflow_providers_imednet", "providers-airflow"),
    ("imednet_workflows", "plugins-workflows"),
    ("imednet_sinks", "plugins-sinks"),
    ("imednet_tui", "plugins-tui"),
    ("imednet", "core"),
)


def _normalize_path(file_path: str) -> str:
    """Normalize OS separators and leading relative prefixes in repo paths."""
    normalized = file_path.strip().replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _resolve_repo_root(repo_root: str | os.PathLike[str] | None) -> Path:
    """Resolve the workspace root directory."""
    if repo_root is not None:
        return Path(repo_root).resolve()
    cwd = Path.cwd().resolve()
    if (cwd / "packages").is_dir() or (cwd / "tests").is_dir():
        return cwd
    return Path(__file__).resolve().parents[1]


def _is_packaged_markdown_path(normalized: str) -> bool:
    """Return True for Markdown files shipped inside a package distribution."""
    if not normalized.endswith(".md") or not normalized.startswith("packages/"):
        return False
    parts = normalized.split("/")
    if len(parts) < 3 or not parts[1]:
        return False
    if len(parts) == 3 and parts[2] == "README.md":
        return True
    return len(parts) >= 4 and parts[2] == "src"


def is_quality_ignored_path(file_path: str) -> bool:
    """Return True when a changed path requires no workspace quality or typing run."""
    normalized = _normalize_path(file_path)
    if _is_packaged_markdown_path(normalized):
        return False
    return normalized.startswith(_QUALITY_IGNORED_PREFIXES) or normalized.endswith(".md")


def is_ignored_path(file_path: str) -> bool:
    """Return True when a changed path requires no package build or test run."""
    normalized = _normalize_path(file_path)
    if _is_packaged_markdown_path(normalized):
        return False
    return normalized.startswith(_IGNORED_PREFIXES) or normalized.endswith(".md")


def is_docs_impacting_path(file_path: str) -> bool:
    """Return True when a changed path requires running the documentation validation job."""
    normalized = _normalize_path(file_path)
    if normalized.startswith(_DOCS_IMPACTING_PREFIXES) or normalized in _DOCS_IMPACTING_FILES:
        return True
    if normalized.startswith("packages/"):
        parts = normalized.split("/")
        if len(parts) == 3 and bool(parts[1]) and parts[2] in _DOCS_IMPACTING_PACKAGE_FILES:
            return True
        return len(parts) >= 4 and bool(parts[1]) and parts[2] == "src"
    return False


def is_live_test_path(file_path: str) -> bool:
    """Return True when a path lies inside tests/live/."""
    normalized = _normalize_path(file_path)
    return normalized == "tests/live" or normalized.startswith("tests/live/")


def is_workspace_contract_test(file_path: str) -> bool:
    """Return True when a path belongs to the shared workspace contract test suite."""
    normalized = _normalize_path(file_path)
    return normalized in _WORKSPACE_CONTRACT_TEST_SET


def select_workspace_contract_tests(
    *,
    repo_root: str | os.PathLike[str] | None = None,
) -> list[str]:
    """Return the canonical sorted list of existing shared workspace contract test files."""
    root = _resolve_repo_root(repo_root)
    return sorted(path for path in WORKSPACE_CONTRACT_TESTS if (root / path).is_file())


def parse_dependency_name(dep_str: str) -> str:
    """Extract the base package name from a PEP 508 dependency string.

    This safely strips out optional extras, version bounds, and environment markers.
    """
    match = re.match(r"^([a-zA-Z0-9](?:[a-zA-Z0-9._-]*[a-zA-Z0-9])?)", dep_str.strip())
    if match:
        return match.group(1)
    return dep_str.strip()


def map_import_to_package(module_name: str) -> str | None:
    """Map a Python module path to a workspace package directory name, if owned."""
    cleaned = module_name.strip().lstrip(".")
    if not cleaned:
        return None
    for prefix, pkg_dir in IMPORT_PREFIX_TO_PACKAGE:
        if cleaned == prefix or cleaned.startswith(f"{prefix}."):
            return pkg_dir
    return None


def _resolve_local_test_module(
    module_name: str,
    current_file: Path,
    root: Path,
    *,
    level: int = 0,
) -> Path | None:
    """Resolve an import targeting a local test helper/fixture module under ``root``."""
    if level > 0:
        base_dir = current_file.parent
        for _ in range(level - 1):
            base_dir = base_dir.parent
        parts = [part for part in module_name.split(".") if part]
        candidate_base = base_dir.joinpath(*parts)
    else:
        if not (module_name == "tests" or module_name.startswith("tests.")):
            return None
        candidate_base = root.joinpath(*module_name.split("."))

    for candidate in (candidate_base.with_suffix(".py"), candidate_base / "__init__.py"):
        if candidate.is_file():
            resolved = candidate.resolve()
            try:
                resolved.relative_to(root)
            except ValueError:
                return None
            return resolved
    return None


def _is_fixture_decorator(decorator: ast.expr) -> tuple[bool, str | None]:
    """Return (is_fixture, explicit_name) for a pytest/pytest_asyncio fixture decorator."""
    target = decorator.func if isinstance(decorator, ast.Call) else decorator
    is_fixture = (isinstance(target, ast.Name) and target.id == "fixture") or (
        isinstance(target, ast.Attribute) and target.attr == "fixture"
    )
    if not is_fixture:
        return False, None
    if isinstance(decorator, ast.Call):
        for kw in decorator.keywords:
            if (
                kw.arg == "name"
                and isinstance(kw.value, ast.Constant)
                and isinstance(kw.value.value, str)
            ):
                return True, kw.value.value
    return True, None


def _extract_direct_imports_and_locals(
    tree: ast.AST,
    file_path: Path,
    root: Path,
) -> tuple[set[str], set[Path], dict[str, set[str]]]:
    """Extract workspace packages, local helper module paths, and bound symbol->packages."""
    direct_packages: set[str] = set()
    local_modules: set[Path] = set()
    symbol_packages: dict[str, set[str]] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                pkg = map_import_to_package(alias.name)
                bound_name = alias.asname or alias.name.split(".", 1)[0]
                if pkg:
                    direct_packages.add(pkg)
                    symbol_packages.setdefault(bound_name, set()).add(pkg)
                else:
                    local = _resolve_local_test_module(alias.name, file_path, root)
                    if local is not None:
                        local_modules.add(local)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level > 0:
                local_base = _resolve_local_test_module(base, file_path, root, level=node.level)
                if local_base is not None:
                    local_modules.add(local_base)
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    sub_mod = f"{base}.{alias.name}" if base else alias.name
                    local_sub = _resolve_local_test_module(
                        sub_mod, file_path, root, level=node.level
                    )
                    if local_sub is not None:
                        local_modules.add(local_sub)
            else:
                base_pkg = map_import_to_package(base) if base else None
                if base_pkg:
                    direct_packages.add(base_pkg)
                elif base:
                    local_base = _resolve_local_test_module(base, file_path, root)
                    if local_base is not None:
                        local_modules.add(local_base)

                for alias in node.names:
                    if alias.name == "*":
                        continue
                    bound_name = alias.asname or alias.name
                    full_name = f"{base}.{alias.name}" if base else alias.name
                    pkg = map_import_to_package(full_name) or base_pkg
                    if pkg:
                        direct_packages.add(pkg)
                        symbol_packages.setdefault(bound_name, set()).add(pkg)
                    else:
                        local_sub = _resolve_local_test_module(full_name, file_path, root)
                        if local_sub is not None:
                            local_modules.add(local_sub)

    return direct_packages, local_modules, symbol_packages


def _index_conftest_fixtures(
    conftest_path: Path,
    root: Path,
) -> dict[str, set[str]]:
    """Map fixture names defined in ``conftest_path`` to workspace packages they use."""
    source = conftest_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(conftest_path))

    # Build top-level symbol -> packages map (including local helpers imported by conftest).
    module_symbol_pkgs: dict[str, set[str]] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                bound = alias.asname or alias.name.split(".", 1)[0]
                pkg = map_import_to_package(alias.name)
                if pkg:
                    module_symbol_pkgs.setdefault(bound, set()).add(pkg)
                else:
                    local = _resolve_local_test_module(alias.name, conftest_path, root)
                    if local is not None:
                        pkgs = _scan_module_packages(local, root, visited={conftest_path})
                        if pkgs:
                            module_symbol_pkgs.setdefault(bound, set()).update(pkgs)
        elif isinstance(stmt, ast.ImportFrom):
            base = stmt.module or ""
            base_pkg = map_import_to_package(base) if stmt.level == 0 and base else None
            local_base = _resolve_local_test_module(base, conftest_path, root, level=stmt.level)
            local_base_pkgs = (
                _scan_module_packages(local_base, root, visited={conftest_path})
                if local_base is not None
                else set()
            )
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                bound = alias.asname or alias.name
                full = f"{base}.{alias.name}" if base else alias.name
                pkg = (map_import_to_package(full) or base_pkg) if stmt.level == 0 else None
                if pkg:
                    module_symbol_pkgs.setdefault(bound, set()).add(pkg)
                elif local_base_pkgs:
                    module_symbol_pkgs.setdefault(bound, set()).update(local_base_pkgs)

    fixture_pkgs: dict[str, set[str]] = {}
    fixture_deps: dict[str, set[str]] = {}

    for stmt in tree.body:
        if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        fixture_name: str | None = None
        for dec in stmt.decorator_list:
            is_fix, explicit_name = _is_fixture_decorator(dec)
            if is_fix:
                fixture_name = explicit_name or stmt.name
                break
        if fixture_name is None:
            continue

        direct_pkgs, local_mods, _ = _extract_direct_imports_and_locals(stmt, conftest_path, root)
        pkgs = set(direct_pkgs)
        for local_mod in local_mods:
            pkgs.update(_scan_module_packages(local_mod, root, visited={conftest_path}))
        for node in ast.walk(stmt):
            if isinstance(node, ast.Name) and node.id in module_symbol_pkgs:
                pkgs.update(module_symbol_pkgs[node.id])

        fixture_pkgs[fixture_name] = pkgs
        fixture_deps[fixture_name] = {arg.arg for arg in stmt.args.args}

    # Propagate fixture-to-fixture dependencies within the same conftest.
    changed = True
    while changed:
        changed = False
        for fname, deps in fixture_deps.items():
            for dep in deps:
                if dep in fixture_pkgs:
                    before = len(fixture_pkgs[fname])
                    fixture_pkgs[fname].update(fixture_pkgs[dep])
                    if len(fixture_pkgs[fname]) > before:
                        changed = True

    return fixture_pkgs


def _requested_fixture_names(tree: ast.AST) -> set[str]:
    """Collect pytest fixture parameter names requested by test functions and fixtures."""
    requested: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            is_test = node.name.startswith("test_")
            is_fixture = any(_is_fixture_decorator(dec)[0] for dec in node.decorator_list)
            if is_test or is_fixture:
                for arg in node.args.args:
                    if arg.arg not in {"self", "cls"}:
                        requested.add(arg.arg)
            for dec in node.decorator_list:
                if (
                    isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Attribute)
                    and dec.func.attr == "usefixtures"
                ):
                    for call_arg in dec.args:
                        if isinstance(call_arg, ast.Constant) and isinstance(call_arg.value, str):
                            requested.add(call_arg.value)
    return requested


def _ancestor_conftest_files(file_path: Path, root: Path) -> list[Path]:
    """Return ancestor conftest.py files from ``file_path.parent`` up to ``root``."""
    conftests: list[Path] = []
    current = file_path.parent
    while True:
        candidate = current / "conftest.py"
        if candidate.is_file() and candidate.resolve() != file_path.resolve():
            conftests.append(candidate.resolve())
        if current in {root, current.parent}:
            break
        current = current.parent
    return conftests


def _scan_module_packages(
    file_path: Path,
    root: Path,
    *,
    visited: set[Path],
    conftest_cache: dict[Path, dict[str, set[str]]] | None = None,
    include_fixtures: bool = False,
) -> set[str]:
    """Recursively scan ``file_path`` and its local test helpers for workspace package imports."""
    resolved = file_path.resolve()
    if resolved in visited:
        return set()
    visited.add(resolved)

    source = resolved.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(resolved))

    direct_pkgs, local_modules, _ = _extract_direct_imports_and_locals(tree, resolved, root)
    packages = set(direct_pkgs)

    for local_mod in sorted(local_modules):
        packages.update(
            _scan_module_packages(
                local_mod,
                root,
                visited=visited,
                conftest_cache=conftest_cache,
                include_fixtures=False,
            )
        )

    if include_fixtures:
        requested = _requested_fixture_names(tree)
        if requested:
            cache = conftest_cache if conftest_cache is not None else {}
            for conftest_path in _ancestor_conftest_files(resolved, root):
                if conftest_path not in cache:
                    cache[conftest_path] = _index_conftest_fixtures(conftest_path, root)
                fixture_map = cache[conftest_path]
                for fixture_name in requested:
                    if fixture_name in fixture_map:
                        packages.update(fixture_map[fixture_name])

    return packages


def scan_test_file_packages(
    file_path: str | os.PathLike[str],
    *,
    repo_root: str | os.PathLike[str] | None = None,
    conftest_cache: dict[Path, dict[str, set[str]]] | None = None,
) -> set[str]:
    """Return workspace package directory names imported (directly or transitively) by a test file.

    Raises ``OSError`` or ``SyntaxError`` when the file is missing or cannot be parsed.
    """
    root = _resolve_repo_root(repo_root)
    raw = Path(file_path)
    target = raw.resolve() if raw.is_absolute() else (root / _normalize_path(os.fspath(raw)))
    return _scan_module_packages(
        target,
        root,
        visited=set(),
        conftest_cache=conftest_cache,
        include_fixtures=True,
    )


def discover_non_live_test_files(
    repo_root: str | os.PathLike[str] | None = None,
) -> list[str]:
    """Discover all non-live ``test_*.py`` files in ``tests/`` and ``packages/*/tests/``."""
    root = _resolve_repo_root(repo_root)
    discovered: set[str] = set()

    top_tests = root / "tests"
    if top_tests.is_dir():
        for path in top_tests.rglob("test_*.py"):
            rel = path.relative_to(root).as_posix()
            if not is_live_test_path(rel):
                discovered.add(rel)

    packages_dir = root / "packages"
    if packages_dir.is_dir():
        for pkg_tests in packages_dir.glob("*/tests"):
            if not pkg_tests.is_dir():
                continue
            for path in pkg_tests.rglob("test_*.py"):
                rel = path.relative_to(root).as_posix()
                if "/live/" not in rel:
                    discovered.add(rel)

    return sorted(discovered)


def select_package_tests(
    package: str,
    *,
    repo_root: str | os.PathLike[str] | None = None,
) -> list[str]:
    """Return the exact sorted list of non-live test file paths for ``package``."""
    if package not in PACKAGE_COVERAGE_TARGETS:
        valid = ", ".join(PACKAGE_COVERAGE_TARGETS)
        raise ValueError(f"Unknown package {package!r}. Expected one of: {valid}")

    root = _resolve_repo_root(repo_root)
    conftest_cache: dict[Path, dict[str, set[str]]] = {}
    selected: list[str] = []

    for rel_path in discover_non_live_test_files(root):
        if is_workspace_contract_test(rel_path):
            continue

        local_pkg: str | None = None
        if rel_path.startswith("packages/"):
            parts = rel_path.split("/")
            if len(parts) >= 3 and parts[2] == "tests":
                local_pkg = parts[1]

        try:
            imported_pkgs = scan_test_file_packages(
                rel_path,
                repo_root=root,
                conftest_cache=conftest_cache,
            )
        except (OSError, SyntaxError):
            # Include unparseable files in every package so broken tests fail loudly.
            selected.append(rel_path)
            continue

        owners = set(imported_pkgs)
        if local_pkg is not None:
            owners.add(local_pkg)
        elif not owners:
            owners.add("core")

        if package in owners:
            selected.append(rel_path)

    return sorted(selected)


def discover_package_test_import_deps(
    packages: Mapping[str, Mapping[str, Any]],
    *,
    repo_root: str | os.PathLike[str] | None = None,
) -> dict[str, set[str]]:
    """Map each package dir to other workspace packages imported by its ``packages/<pkg>/tests/``."""
    root = _resolve_repo_root(repo_root)
    conftest_cache: dict[Path, dict[str, set[str]]] = {}
    deps: dict[str, set[str]] = {pkg_dir: set() for pkg_dir in packages}

    for pkg_dir in packages:
        pkg_tests = root / "packages" / pkg_dir / "tests"
        if not pkg_tests.is_dir():
            continue
        for path in pkg_tests.rglob("test_*.py"):
            rel = path.relative_to(root).as_posix()
            if "/live/" in rel:
                continue
            try:
                imported = scan_test_file_packages(
                    rel,
                    repo_root=root,
                    conftest_cache=conftest_cache,
                )
            except (OSError, SyntaxError):
                continue
            for dep_pkg in imported:
                if dep_pkg in packages and dep_pkg != pkg_dir:
                    deps[pkg_dir].add(dep_pkg)

    return deps


def _resolve_package_dirs(
    candidates: Sequence[tuple[str, str]],
    packages: Mapping[str, Mapping[str, Any]],
    name_to_dir: Mapping[str, str],
) -> set[str]:
    """Resolve canonical (dir_name, package_name) candidates against loaded workspace packages."""
    resolved: set[str] = set()
    for dir_name, pkg_name in candidates:
        if dir_name in packages:
            resolved.add(dir_name)
        elif pkg_name in name_to_dir:
            resolved.add(name_to_dir[pkg_name])
    return resolved


def _owners_for_top_level_test_ast(
    normalized: str,
    packages: Mapping[str, Mapping[str, Any]],
    name_to_dir: Mapping[str, str],
    *,
    repo_root: Path,
    conftest_cache: dict[Path, dict[str, set[str]]],
) -> set[str]:
    """Determine owning package directories for a ``tests/`` path via AST imports.

    Falls back to all workspace packages for shared test infrastructure or when
    the test file is deleted/missing or cannot be parsed.
    """
    if is_live_test_path(normalized):
        return set()

    if normalized in _SHARED_TEST_FILES or normalized.startswith(_SHARED_TEST_PREFIXES):
        return set(packages.keys())

    target = repo_root / normalized
    if not target.is_file():
        return set(packages.keys())

    try:
        imported = scan_test_file_packages(
            normalized,
            repo_root=repo_root,
            conftest_cache=conftest_cache,
        )
    except (OSError, SyntaxError):
        return set(packages.keys())

    if not imported:
        return _resolve_package_dirs([("core", "imednet")], packages, name_to_dir)

    candidates = [
        (pkg_dir, _PACKAGE_DIR_TO_NAME.get(pkg_dir, pkg_dir)) for pkg_dir in sorted(imported)
    ]
    resolved = _resolve_package_dirs(candidates, packages, name_to_dir)
    return resolved or _resolve_package_dirs([("core", "imednet")], packages, name_to_dir)


def _expand_test_packages(
    seed_packages: set[str],
    packages: Mapping[str, Mapping[str, Any]],
    *,
    repo_root: Path,
) -> set[str]:
    """Expand seed packages through required, optional, and AST test-import reverse deps."""
    name_to_dir = {
        str(info["name"]): dir_name for dir_name, info in packages.items() if info.get("name")
    }

    behavior_changed = set(seed_packages)
    added = True
    while added:
        added = False
        for pkg_dir, info in packages.items():
            if pkg_dir in behavior_changed:
                continue
            for dep in info.get("deps", []):
                dep_dir = name_to_dir.get(dep)
                if dep_dir and dep_dir in behavior_changed:
                    behavior_changed.add(pkg_dir)
                    added = True
                    break

    optional_test_impacted: set[str] = set()
    for pkg_dir, info in packages.items():
        if pkg_dir in behavior_changed:
            continue
        for dep in info.get("optional_deps", []):
            dep_dir = name_to_dir.get(dep)
            if dep_dir and dep_dir in behavior_changed:
                optional_test_impacted.add(pkg_dir)
                break

    test_import_deps = discover_package_test_import_deps(packages, repo_root=repo_root)
    ast_test_impacted: set[str] = set()
    for pkg_dir, imported_deps in test_import_deps.items():
        if pkg_dir in behavior_changed:
            continue
        if imported_deps & behavior_changed:
            ast_test_impacted.add(pkg_dir)

    return behavior_changed.union(optional_test_impacted, ast_test_impacted)


def plan_ci_impact(
    changed_files: Sequence[str],
    packages: Mapping[str, Mapping[str, Any]],
    *,
    repo_root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Determine which monorepo packages and workspace gates must run for changed paths."""
    cleaned_files = [line.strip() for line in changed_files if line.strip()]

    def fallback(*, run_docs: bool = True) -> dict[str, Any]:
        all_pkgs = list(packages.keys())
        return {
            "test": all_pkgs,
            "build": list(all_pkgs),
            "quality": True,
            "docs": run_docs,
            "contracts": True,
        }

    if not cleaned_files:
        return fallback(run_docs=True)

    run_quality = not all(is_quality_ignored_path(path) for path in cleaned_files)
    run_docs = any(is_docs_impacting_path(path) for path in cleaned_files)

    if all(is_ignored_path(path) for path in cleaned_files):
        return {
            "test": [],
            "build": [],
            "quality": run_quality,
            "docs": run_docs,
            "contracts": False,
        }

    root = _resolve_repo_root(repo_root)
    name_to_dir = {
        str(info["name"]): dir_name for dir_name, info in packages.items() if info.get("name")
    }
    conftest_cache: dict[Path, dict[str, set[str]]] = {}
    build_impacted: set[str] = set()
    test_only_impacted: set[str] = set()
    contracts_impacted = False

    for file_path in cleaned_files:
        normalized = _normalize_path(file_path)

        if is_ignored_path(normalized):
            continue

        if normalized.startswith("packages/"):
            parts = normalized.split("/")
            if len(parts) > 1 and parts[1] in packages:
                changed_pkg_dir = parts[1]
                if len(parts) > 2 and parts[2] == "tests":
                    test_only_impacted.add(changed_pkg_dir)
                else:
                    build_impacted.add(changed_pkg_dir)
                continue

        if normalized.startswith("tests/"):
            if is_live_test_path(normalized):
                continue
            if is_workspace_contract_test(normalized):
                contracts_impacted = True
                continue
            owners = _owners_for_top_level_test_ast(
                normalized,
                packages,
                name_to_dir,
                repo_root=root,
                conftest_cache=conftest_cache,
            )
            if owners:
                test_only_impacted.update(owners)
                continue

        return fallback(run_docs=True)

    expanded_build_tests = _expand_test_packages(build_impacted, packages, repo_root=root)
    test_impacted = expanded_build_tests.union(test_only_impacted)
    ordered_build = [pkg for pkg in packages if pkg in build_impacted]
    ordered_test = [pkg for pkg in packages if pkg in test_impacted]
    run_contracts = bool(ordered_test or ordered_build or contracts_impacted)
    return {
        "build": ordered_build,
        "test": ordered_test,
        "quality": run_quality,
        "docs": run_docs,
        "contracts": run_contracts,
    }


def plan_release_test_packages(
    release_packages: Sequence[str],
    packages: Mapping[str, Mapping[str, Any]],
    *,
    repo_root: str | os.PathLike[str] | None = None,
) -> list[str]:
    """Compute release verification test packages from released packages and workspace manifests."""
    seed: set[str] = set()
    for pkg in release_packages:
        cleaned = pkg.strip()
        if cleaned not in packages:
            valid = ", ".join(packages)
            raise ValueError(f"Unknown release package {pkg!r}. Expected one of: {valid}")
        seed.add(cleaned)

    if not seed:
        return []

    root = _resolve_repo_root(repo_root)
    expanded = _expand_test_packages(seed, packages, repo_root=root)
    return [pkg for pkg in packages if pkg in expanded]


def _deduplicate_dependencies(raw_deps: Sequence[str]) -> list[str]:
    """Return deduplicated PEP 508 base package names in first-seen order."""
    return list(dict.fromkeys(parse_dependency_name(dep) for dep in raw_deps))


def load_workspace_packages(root: str | os.PathLike[str] = ".") -> dict[str, dict[str, Any]]:
    """Load package names, required dependencies, and optional dependencies from manifests."""
    packages: dict[str, dict[str, Any]] = {}
    pattern = os.path.join(os.fspath(root), "packages", "*", "pyproject.toml")
    for pyproject in sorted(glob.glob(pattern)):
        with open(pyproject, "rb") as f:
            data = tomllib.load(f)
        pkg_dir = os.path.basename(os.path.dirname(pyproject))
        project = data.get("project", {})
        pkg_name = project.get("name")
        deps = list(project.get("dependencies", []))
        raw_optional_deps: list[str] = []
        optional_groups = project.get("optional-dependencies", {})
        if isinstance(optional_groups, Mapping):
            for group_deps in optional_groups.values():
                if isinstance(group_deps, Sequence) and not isinstance(group_deps, (str, bytes)):
                    raw_optional_deps.extend(group_deps)
        packages[pkg_dir] = {
            "name": pkg_name,
            "deps": _deduplicate_dependencies(deps),
            "optional_deps": _deduplicate_dependencies(raw_optional_deps),
        }
    return packages


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Compute impacted monorepo packages, AST-routed package test targets, "
            "or release verification test packages."
        )
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Path to the repository root directory (defaults to current working directory).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--select-tests",
        metavar="PACKAGE",
        default=None,
        help="Print JSON with coverage argument (--cov=<module>) and sorted test paths for PACKAGE.",
    )
    mode.add_argument(
        "--select-contracts",
        action="store_true",
        help="Print JSON with sorted shared workspace contract test paths.",
    )
    mode.add_argument(
        "--release-test-packages",
        metavar="PACKAGES_JSON",
        default=None,
        help="Print JSON array of test packages required to verify released PACKAGES_JSON.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for CI impact planning, test selection, and release test planning."""
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    root = _resolve_repo_root(args.repo_root)

    if args.select_contracts:
        print(json.dumps({"tests": select_workspace_contract_tests(repo_root=root)}))
        return 0

    if args.select_tests is not None:
        package = args.select_tests.strip()
        if package not in PACKAGE_COVERAGE_TARGETS:
            valid = ", ".join(PACKAGE_COVERAGE_TARGETS)
            print(
                f"Unknown package {package!r}. Expected one of: {valid}",
                file=sys.stderr,
            )
            return 1
        cov_target = PACKAGE_COVERAGE_TARGETS[package]
        tests = select_package_tests(package, repo_root=root)
        print(
            json.dumps(
                {
                    "package": package,
                    "cov": f"--cov={cov_target}",
                    "cov_target": cov_target,
                    "tests": tests,
                }
            )
        )
        return 0

    packages = load_workspace_packages(root)

    if args.release_test_packages is not None:
        try:
            parsed = json.loads(args.release_test_packages)
        except json.JSONDecodeError as exc:
            print(f"Invalid JSON for --release-test-packages: {exc}", file=sys.stderr)
            return 1
        if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
            print(
                "--release-test-packages expects a JSON array of package directory names.",
                file=sys.stderr,
            )
            return 1
        try:
            test_packages = plan_release_test_packages(parsed, packages, repo_root=root)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps(test_packages))
        return 0

    changed_files = sys.stdin.read().splitlines()
    print(json.dumps(plan_ci_impact(changed_files, packages, repo_root=root)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
