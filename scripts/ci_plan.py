"""Compute impacted monorepo packages and AST-routed test suites."""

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

_DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[1]
_QUALITY_IGNORED_PREFIXES = ("docs/", ".agents/")
_IGNORED_PREFIXES = (*_QUALITY_IGNORED_PREFIXES, "examples/")
_SHARED_TEST_PREFIXES = ("tests/fixtures/", "tests/utils/", "tests/typing/")
_SHARED_TEST_FILES = frozenset({"tests/__init__.py", "tests/conftest.py"})

WORKSPACE_PACKAGE_MODULES: dict[str, tuple[str, ...]] = {
    "core": ("imednet",),
    "plugins-workflows": ("imednet_workflows",),
    "plugins-sinks": ("imednet_sinks",),
    "plugins-tui": ("imednet_tui",),
    "providers-airflow": (
        "apache_airflow_providers_imednet",
        "airflow.providers.imednet",
    ),
}

PACKAGE_COVERAGE_MODULE: dict[str, str] = {
    "core": "imednet",
    "plugins-workflows": "imednet_workflows",
    "plugins-sinks": "imednet_sinks",
    "plugins-tui": "imednet_tui",
    "providers-airflow": "apache_airflow_providers_imednet",
}

_MODULE_PREFIX_TO_PACKAGE: tuple[tuple[str, str], ...] = tuple(
    sorted(
        (
            (module_name, pkg_dir)
            for pkg_dir, modules in WORKSPACE_PACKAGE_MODULES.items()
            for module_name in modules
        ),
        key=lambda item: len(item[0]),
        reverse=True,
    )
)


def _normalize_path(file_path: str) -> str:
    """Normalize OS separators and leading relative prefixes in repo paths."""
    normalized = file_path.strip().replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _is_live_test_path(normalized: str) -> bool:
    """Return True when a repo-relative path lives under tests/live/."""
    return normalized == "tests/live" or normalized.startswith("tests/live/")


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


def parse_dependency_name(dep_str: str) -> str:
    """Extract the base package name from a PEP 508 dependency string.

    This safely strips out optional extras, version bounds, and environment markers.
    """
    match = re.match(r"^([a-zA-Z0-9](?:[a-zA-Z0-9._-]*[a-zA-Z0-9])?)", dep_str.strip())
    if match:
        return match.group(1)
    return dep_str.strip()


def map_module_to_package(module_name: str) -> str | None:
    """Map an imported Python module path to its owning workspace package directory."""
    cleaned = module_name.strip()
    if not cleaned:
        return None
    for prefix, pkg_dir in _MODULE_PREFIX_TO_PACKAGE:
        if cleaned == prefix or cleaned.startswith(f"{prefix}."):
            return pkg_dir
    return None


def discover_non_live_test_files(root: str | os.PathLike[str] = _DEFAULT_REPO_ROOT) -> list[str]:
    """Discover all non-live ``test_*.py`` files under ``tests/`` and ``packages/*/tests/``."""
    root_path = Path(root).resolve()
    discovered: set[str] = set()

    top_tests = root_path / "tests"
    if top_tests.is_dir():
        for path in top_tests.rglob("test_*.py"):
            if not path.is_file():
                continue
            rel = path.relative_to(root_path).as_posix()
            if not _is_live_test_path(rel):
                discovered.add(rel)

    packages_dir = root_path / "packages"
    if packages_dir.is_dir():
        for pkg_tests in packages_dir.glob("*/tests"):
            if not pkg_tests.is_dir():
                continue
            for path in pkg_tests.rglob("test_*.py"):
                if not path.is_file():
                    continue
                discovered.add(path.relative_to(root_path).as_posix())

    return sorted(discovered)


def _is_fixture_decorator(decorator: ast.expr) -> bool:
    """Return True when *decorator* is a pytest or pytest_asyncio fixture decorator."""
    target = decorator.func if isinstance(decorator, ast.Call) else decorator
    if isinstance(target, ast.Name):
        return target.id == "fixture"
    if isinstance(target, ast.Attribute):
        return target.attr == "fixture"
    return False


def _fixture_name_from_func(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """Extract the registered pytest fixture name from a decorated function definition."""
    for dec in node.decorator_list:
        if not _is_fixture_decorator(dec):
            continue
        if isinstance(dec, ast.Call):
            for kw in dec.keywords:
                if (
                    kw.arg == "name"
                    and isinstance(kw.value, ast.Constant)
                    and isinstance(kw.value.value, str)
                ):
                    return kw.value.value
    return node.name


def _collect_string_constants(tree: ast.Module) -> dict[str, str]:
    """Collect simple top-level ``NAME = "..."`` string assignments in a module."""
    constants: dict[str, str] = {}
    for stmt in tree.body:
        if (
            isinstance(stmt, ast.Assign)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    constants[target.id] = stmt.value.value
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            constants[stmt.target.id] = stmt.value.value
    return constants


def _resolve_relative_module(
    rel_file: Path,
    level: int,
    module: str | None,
) -> str | None:
    """Resolve a relative import to a repo-relative dotted module path."""
    base_parts = list(rel_file.parent.parts)
    up = level - 1
    if up > len(base_parts):
        return None
    target_parts = base_parts[: len(base_parts) - up]
    if module:
        target_parts.extend(module.split("."))
    if not target_parts:
        return None
    return ".".join(target_parts)


def _extract_imports_from_node(
    node: ast.AST,
    rel_file: Path,
    string_constants: Mapping[str, str],
) -> tuple[set[str], list[tuple[str, str | None]]]:
    """Extract imported module names and ``(module, symbol)`` edges from an AST subtree."""
    module_names: set[str] = set()
    symbol_imports: list[tuple[str, str | None]] = []

    for child in ast.walk(node):
        if isinstance(child, ast.Import):
            for alias in child.names:
                module_names.add(alias.name)
                symbol_imports.append((alias.name, None))
        elif isinstance(child, ast.ImportFrom):
            if child.level == 0 and child.module:
                base_mod = child.module
            elif child.level > 0:
                base_mod = _resolve_relative_module(rel_file, child.level, child.module) or ""
            else:
                base_mod = ""
            if not base_mod:
                continue
            module_names.add(base_mod)
            for alias in child.names:
                if alias.name == "*":
                    symbol_imports.append((base_mod, None))
                else:
                    module_names.add(f"{base_mod}.{alias.name}")
                    symbol_imports.append((base_mod, alias.name))
        elif isinstance(child, ast.Call):
            func = child.func
            is_import_module = (
                isinstance(func, ast.Attribute) and func.attr == "import_module"
            ) or (isinstance(func, ast.Name) and func.id == "import_module")
            if is_import_module and child.args:
                arg0 = child.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    module_names.add(arg0.value)
                    symbol_imports.append((arg0.value, None))
                elif isinstance(arg0, ast.Name) and arg0.id in string_constants:
                    resolved = string_constants[arg0.id]
                    module_names.add(resolved)
                    symbol_imports.append((resolved, None))

    return module_names, symbol_imports


def _extract_requested_fixtures(tree: ast.Module) -> set[str]:
    """Collect pytest fixture names referenced by test functions, fixtures, and decorators."""
    requested: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            is_test_or_fixture = node.name.startswith("test_") or any(
                _is_fixture_decorator(dec) for dec in node.decorator_list
            )
            if is_test_or_fixture:
                for arg in (
                    *node.args.posonlyargs,
                    *node.args.args,
                    *node.args.kwonlyargs,
                ):
                    if arg.arg not in {"self", "cls"}:
                        requested.add(arg.arg)
            for dec in node.decorator_list:
                if isinstance(dec, ast.Call):
                    func = dec.func
                    if isinstance(func, ast.Attribute) and func.attr == "usefixtures":
                        for dec_arg in dec.args:
                            if isinstance(dec_arg, ast.Constant) and isinstance(dec_arg.value, str):
                                requested.add(dec_arg.value)
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "getfixturevalue" and node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    requested.add(arg0.value)
    return requested


class _ASTImportScanner:
    """Cached AST import scanner resolving direct, helper, and conftest fixture imports."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self._ast_cache: dict[Path, ast.Module] = {}
        self._conftest_cache: dict[
            Path,
            tuple[
                set[str],
                dict[str, tuple[ast.FunctionDef | ast.AsyncFunctionDef, set[str]]],
                dict[str, ast.AST],
                dict[str, str],
            ],
        ] = {}

    def _parse(self, path: Path) -> ast.Module:
        resolved = path.resolve()
        cached = self._ast_cache.get(resolved)
        if cached is not None:
            return cached
        source = resolved.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(resolved))
        self._ast_cache[resolved] = tree
        return tree

    def _resolve_local_test_module(self, dotted_module: str) -> Path | None:
        """Resolve a local ``tests.*`` or package-test dotted module to a Python file."""
        if not dotted_module.startswith(("tests.", "packages.")) and dotted_module != "tests":
            return None
        parts = dotted_module.split(".")
        candidate_file = self.root.joinpath(*parts).with_suffix(".py")
        if candidate_file.is_file():
            return candidate_file
        candidate_init = self.root.joinpath(*parts, "__init__.py")
        if candidate_init.is_file():
            return candidate_init
        return None

    def _inspect_conftest(
        self, conftest_path: Path
    ) -> tuple[
        set[str],
        dict[str, tuple[ast.FunctionDef | ast.AsyncFunctionDef, set[str]]],
        dict[str, ast.AST],
        dict[str, str],
    ]:
        resolved = conftest_path.resolve()
        cached = self._conftest_cache.get(resolved)
        if cached is not None:
            return cached

        tree = self._parse(resolved)
        rel_file = resolved.relative_to(self.root)
        constants = _collect_string_constants(tree)

        top_level_modules: set[str] = set()
        fixtures: dict[str, tuple[ast.FunctionDef | ast.AsyncFunctionDef, set[str]]] = {}
        symbols: dict[str, ast.AST] = {}

        for stmt in tree.body:
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                mods, _ = _extract_imports_from_node(stmt, rel_file, constants)
                top_level_modules.update(mods)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                symbols[stmt.name] = stmt
                if any(_is_fixture_decorator(dec) for dec in stmt.decorator_list):
                    fixture_name = _fixture_name_from_func(stmt)
                    params = {
                        arg.arg
                        for arg in (
                            *stmt.args.posonlyargs,
                            *stmt.args.args,
                            *stmt.args.kwonlyargs,
                        )
                        if arg.arg not in {"self", "cls"}
                    }
                    fixtures[fixture_name] = (stmt, params)
            elif isinstance(stmt, ast.ClassDef):
                symbols[stmt.name] = stmt
            elif isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        symbols[target.id] = stmt

        result = (top_level_modules, fixtures, symbols, constants)
        self._conftest_cache[resolved] = result
        return result

    def _ancestor_conftests(self, test_path: Path) -> list[Path]:
        """Return ancestor ``conftest.py`` files from the test directory up to repo root."""
        conftests: list[Path] = []
        current = test_path.resolve().parent
        while True:
            candidate = current / "conftest.py"
            if candidate.is_file():
                conftests.append(candidate)
            if current == self.root or self.root not in current.parents:
                break
            current = current.parent
        return conftests

    def _collect_from_symbol_edges(
        self,
        symbol_imports: Sequence[tuple[str, str | None]],
        visited_files: set[Path],
        visited_conftest_symbols: set[tuple[Path, str | None]],
    ) -> set[str]:
        """Follow local ``tests.*`` helper/fixture module imports transitively."""
        collected_pkgs: set[str] = set()
        for mod_name, symbol in symbol_imports:
            resolved_symbol = symbol
            target = self._resolve_local_test_module(mod_name)
            if target is None and resolved_symbol is not None:
                target = self._resolve_local_test_module(f"{mod_name}.{resolved_symbol}")
                if target is not None:
                    resolved_symbol = None
            if target is None:
                continue
            resolved_target = target.resolve()
            if resolved_target.name == "conftest.py":
                key = (resolved_target, resolved_symbol)
                if key in visited_conftest_symbols:
                    continue
                visited_conftest_symbols.add(key)
                try:
                    top_mods, _, symbols, constants = self._inspect_conftest(resolved_target)
                except (OSError, SyntaxError, UnicodeDecodeError):
                    continue
                for mod in top_mods:
                    if (pkg := map_module_to_package(mod)) is not None:
                        collected_pkgs.add(pkg)
                if resolved_symbol and resolved_symbol in symbols:
                    rel_cf = resolved_target.relative_to(self.root)
                    sym_mods, sym_edges = _extract_imports_from_node(
                        symbols[resolved_symbol], rel_cf, constants
                    )
                    for mod in sym_mods:
                        if (pkg := map_module_to_package(mod)) is not None:
                            collected_pkgs.add(pkg)
                    collected_pkgs.update(
                        self._collect_from_symbol_edges(
                            sym_edges, visited_files, visited_conftest_symbols
                        )
                    )
                continue

            if resolved_target in visited_files:
                continue
            visited_files.add(resolved_target)
            try:
                tree = self._parse(resolved_target)
            except (OSError, SyntaxError, UnicodeDecodeError):
                continue
            rel_target = resolved_target.relative_to(self.root)
            constants = _collect_string_constants(tree)
            mods, edges = _extract_imports_from_node(tree, rel_target, constants)
            for mod in mods:
                if (pkg := map_module_to_package(mod)) is not None:
                    collected_pkgs.add(pkg)
            collected_pkgs.update(
                self._collect_from_symbol_edges(edges, visited_files, visited_conftest_symbols)
            )
        return collected_pkgs

    def scan_file_packages(self, file_path: Path) -> set[str]:
        """Return workspace package directories imported directly or transitively by *file_path*."""
        resolved = file_path.resolve()
        tree = self._parse(resolved)
        rel_file = resolved.relative_to(self.root)
        constants = _collect_string_constants(tree)

        direct_mods, symbol_edges = _extract_imports_from_node(tree, rel_file, constants)
        found_pkgs: set[str] = set()
        for mod in direct_mods:
            if (pkg := map_module_to_package(mod)) is not None:
                found_pkgs.add(pkg)

        visited_files: set[Path] = {resolved}
        visited_conftest_symbols: set[tuple[Path, str | None]] = set()
        found_pkgs.update(
            self._collect_from_symbol_edges(symbol_edges, visited_files, visited_conftest_symbols)
        )

        # Resolve ancestor conftest.py top-level imports and requested pytest fixtures.
        requested_fixtures = _extract_requested_fixtures(tree)
        conftests = self._ancestor_conftests(resolved)
        fixture_registry: dict[
            str, tuple[Path, ast.FunctionDef | ast.AsyncFunctionDef, set[str]]
        ] = {}

        for cf_path in conftests:
            try:
                top_mods, cf_fixtures, _, _ = self._inspect_conftest(cf_path)
            except (OSError, SyntaxError, UnicodeDecodeError):
                continue
            for mod in top_mods:
                if (pkg := map_module_to_package(mod)) is not None:
                    found_pkgs.add(pkg)
            for fname, (fnode, fparams) in cf_fixtures.items():
                # Closer conftest.py shadows outer definitions.
                fixture_registry.setdefault(fname, (cf_path, fnode, fparams))

        queue = list(requested_fixtures)
        seen_fixtures: set[str] = set()
        while queue:
            fname = queue.pop()
            if fname in seen_fixtures:
                continue
            seen_fixtures.add(fname)
            entry = fixture_registry.get(fname)
            if entry is None:
                continue
            cf_path, fnode, fparams = entry
            try:
                _, _, _, cf_constants = self._inspect_conftest(cf_path)
            except (OSError, SyntaxError, UnicodeDecodeError):
                continue
            rel_cf = cf_path.resolve().relative_to(self.root)
            f_mods, f_edges = _extract_imports_from_node(fnode, rel_cf, cf_constants)
            for mod in f_mods:
                if (pkg := map_module_to_package(mod)) is not None:
                    found_pkgs.add(pkg)
            found_pkgs.update(
                self._collect_from_symbol_edges(f_edges, visited_files, visited_conftest_symbols)
            )
            for dep_fixture in fparams:
                if dep_fixture not in seen_fixtures:
                    queue.append(dep_fixture)

        return found_pkgs


def _is_shared_test_support_file(normalized_path: str) -> bool:
    """Return True for shared non-test support files (conftest, fixtures, utils, typing)."""
    if normalized_path in _SHARED_TEST_FILES:
        return True
    if normalized_path.startswith(_SHARED_TEST_PREFIXES):
        filename = normalized_path.rsplit("/", 1)[-1]
        return not (filename.startswith("test_") and filename.endswith(".py"))
    return False


def infer_test_file_owners(
    normalized_path: str,
    packages: Mapping[str, Mapping[str, Any]],
    *,
    repo_root: str | os.PathLike[str] = _DEFAULT_REPO_ROOT,
    scanner: _ASTImportScanner | None = None,
) -> set[str] | None:
    """Return owning workspace package dirs for a test path, or ``None`` for full fallback."""
    if _is_live_test_path(normalized_path):
        return set()

    if _is_shared_test_support_file(normalized_path):
        return set(packages.keys())

    root_path = Path(repo_root).resolve()
    target_path = root_path / normalized_path
    if not target_path.is_file():
        return None

    active_scanner = scanner or _ASTImportScanner(root_path)
    try:
        imported_pkgs = active_scanner.scan_file_packages(target_path)
    except (OSError, SyntaxError, UnicodeDecodeError):
        return None

    resolved_owners = {pkg for pkg in imported_pkgs if pkg in packages}
    if resolved_owners:
        return resolved_owners

    parts = normalized_path.split("/")
    if len(parts) > 2 and parts[0] == "packages" and parts[2] == "tests" and parts[1] in packages:
        return {parts[1]}

    if target_path.name.startswith("test_") and target_path.suffix == ".py":
        if "core" in packages:
            return {"core"}
        return set(packages.keys())

    return set(packages.keys())


def build_package_test_map(
    packages: Mapping[str, Mapping[str, Any]],
    *,
    repo_root: str | os.PathLike[str] = _DEFAULT_REPO_ROOT,
) -> dict[str, list[str]]:
    """Map each workspace package directory to its sorted list of AST-routed non-live test files."""
    root_path = Path(repo_root).resolve()
    scanner = _ASTImportScanner(root_path)
    test_map: dict[str, list[str]] = {pkg: [] for pkg in packages}

    for rel_test in discover_non_live_test_files(root_path):
        owners = infer_test_file_owners(rel_test, packages, repo_root=root_path, scanner=scanner)
        if not owners:
            continue
        for pkg in owners:
            if pkg in test_map:
                test_map[pkg].append(rel_test)

    for test_paths in test_map.values():
        test_paths.sort()
    return test_map


def _reverse_ast_test_dependents(
    behavior_changed: set[str],
    packages: Mapping[str, Mapping[str, Any]],
    *,
    repo_root: Path,
) -> set[str]:
    """Return packages whose ``packages/<pkg>/tests/`` import any package in *behavior_changed*."""
    if not behavior_changed:
        return set()
    scanner = _ASTImportScanner(repo_root)
    dependents: set[str] = set()
    packages_dir = repo_root / "packages"
    if not packages_dir.is_dir():
        return dependents

    for pkg_dir in packages:
        if pkg_dir in behavior_changed:
            continue
        pkg_tests_dir = packages_dir / pkg_dir / "tests"
        if not pkg_tests_dir.is_dir():
            continue
        for test_file in sorted(pkg_tests_dir.rglob("test_*.py")):
            if not test_file.is_file():
                continue
            try:
                imported = scanner.scan_file_packages(test_file)
            except (OSError, SyntaxError, UnicodeDecodeError):
                dependents.add(pkg_dir)
                break
            if imported & behavior_changed:
                dependents.add(pkg_dir)
                break
    return dependents


def _expand_dependent_test_packages(
    seed_packages: set[str],
    packages: Mapping[str, Mapping[str, Any]],
    *,
    repo_root: Path,
) -> set[str]:
    """Propagate required deps, one-hop optional deps, and reverse AST test-import deps."""
    name_to_dir = {
        str(info["name"]): dir_name for dir_name, info in packages.items() if info.get("name")
    }
    behavior_changed = {pkg for pkg in seed_packages if pkg in packages}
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

    ast_test_impacted = _reverse_ast_test_dependents(
        behavior_changed,
        packages,
        repo_root=repo_root,
    )
    return behavior_changed.union(optional_test_impacted, ast_test_impacted)


def plan_release_test_packages(
    release_packages: Sequence[str],
    packages: Mapping[str, Mapping[str, Any]],
    *,
    repo_root: str | os.PathLike[str] = _DEFAULT_REPO_ROOT,
) -> list[str]:
    """Compute ordered test packages for a release using manifests and reverse AST test imports."""
    cleaned = [pkg.strip() for pkg in release_packages if pkg.strip()]
    if not cleaned:
        return []
    unknown = [pkg for pkg in cleaned if pkg not in packages]
    if unknown:
        raise ValueError(
            f"Unknown workspace package(s): {', '.join(unknown)}. "
            f"Expected values from: {', '.join(packages)}"
        )

    root_path = Path(repo_root).resolve()
    expanded = _expand_dependent_test_packages(set(cleaned), packages, repo_root=root_path)
    return [pkg for pkg in packages if pkg in expanded]


def select_tests_for_package(
    package_dir: str,
    packages: Mapping[str, Mapping[str, Any]],
    *,
    repo_root: str | os.PathLike[str] = _DEFAULT_REPO_ROOT,
) -> dict[str, Any]:
    """Return the coverage flag and sorted AST-routed non-live test paths for *package_dir*."""
    if package_dir not in packages or package_dir not in PACKAGE_COVERAGE_MODULE:
        raise ValueError(
            f"Unexpected workspace package: {package_dir!r}. "
            f"Expected one of: {', '.join(sorted(PACKAGE_COVERAGE_MODULE))}"
        )
    test_map = build_package_test_map(packages, repo_root=repo_root)
    return {
        "package": package_dir,
        "cov_arg": f"--cov={PACKAGE_COVERAGE_MODULE[package_dir]}",
        "tests": test_map.get(package_dir, []),
    }


def plan_ci_impact(
    changed_files: Sequence[str],
    packages: Mapping[str, Mapping[str, Any]],
    *,
    repo_root: str | os.PathLike[str] = _DEFAULT_REPO_ROOT,
) -> dict[str, Any]:
    """Determine which monorepo packages and workspace gates must run for changed paths."""
    cleaned_files = [line.strip() for line in changed_files if line.strip()]
    root_path = Path(repo_root).resolve()

    def fallback() -> dict[str, Any]:
        all_pkgs = list(packages.keys())
        return {"test": all_pkgs, "build": list(all_pkgs), "quality": True}

    if not cleaned_files:
        return fallback()

    run_quality = not all(is_quality_ignored_path(path) for path in cleaned_files)

    if all(is_ignored_path(path) for path in cleaned_files):
        return {"test": [], "build": [], "quality": run_quality}

    scanner = _ASTImportScanner(root_path)
    build_impacted: set[str] = set()
    test_only_impacted: set[str] = set()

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
                    inferred = infer_test_file_owners(
                        normalized, packages, repo_root=root_path, scanner=scanner
                    )
                    if inferred:
                        test_only_impacted.update(inferred)
                else:
                    build_impacted.add(changed_pkg_dir)
                continue

        if normalized.startswith("tests/"):
            if _is_live_test_path(normalized):
                continue
            owners = infer_test_file_owners(
                normalized, packages, repo_root=root_path, scanner=scanner
            )
            if owners:
                test_only_impacted.update(owners)
                continue

        return fallback()

    expanded_build_tests = _expand_dependent_test_packages(
        build_impacted, packages, repo_root=root_path
    )
    test_impacted = expanded_build_tests.union(test_only_impacted)
    ordered_build = [pkg for pkg in packages if pkg in build_impacted]
    ordered_test = [pkg for pkg in packages if pkg in test_impacted]
    return {"build": ordered_build, "test": ordered_test, "quality": run_quality}


def _deduplicate_dependencies(raw_deps: Sequence[str]) -> list[str]:
    """Return deduplicated PEP 508 base package names in first-seen order."""
    return list(dict.fromkeys(parse_dependency_name(dep) for dep in raw_deps))


def load_workspace_packages(
    root: str | os.PathLike[str] = _DEFAULT_REPO_ROOT,
) -> dict[str, dict[str, Any]]:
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


def _build_arg_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for CI impact, test selection, and release planning."""
    parser = argparse.ArgumentParser(
        description="Compute impacted monorepo packages and AST-routed pytest targets."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=_DEFAULT_REPO_ROOT,
        help="Path to the repository root directory (default: repo root containing scripts/).",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--select-tests",
        metavar="PACKAGE",
        help="Select coverage flag and sorted non-live test paths for a workspace package.",
    )
    mode_group.add_argument(
        "--release-test-packages",
        metavar="PACKAGES_JSON",
        help="Compute JSON array of test packages for a JSON array of releasing packages.",
    )
    parser.add_argument(
        "--format",
        choices=("json", "args"),
        default="json",
        help="Output format for --select-tests (default: json).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Execute CI impact planning, per-package test selection, or release test planning."""
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    repo_root = args.repo_root.resolve()
    packages = load_workspace_packages(repo_root)

    if args.select_tests is not None:
        try:
            selection = select_tests_for_package(args.select_tests, packages, repo_root=repo_root)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if args.format == "args":
            print(selection["cov_arg"])
            for test_path in selection["tests"]:
                print(test_path)
        else:
            print(json.dumps(selection))
        return 0

    if args.release_test_packages is not None:
        try:
            parsed = json.loads(args.release_test_packages)
            if not isinstance(parsed, list) or not all(isinstance(p, str) for p in parsed):
                raise ValueError("--release-test-packages must be a JSON array of strings.")
            test_packages = plan_release_test_packages(parsed, packages, repo_root=repo_root)
        except (json.JSONDecodeError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps(test_packages))
        return 0

    changed_files = sys.stdin.read().splitlines()
    print(json.dumps(plan_ci_impact(changed_files, packages, repo_root=repo_root)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
