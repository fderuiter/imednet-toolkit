from __future__ import annotations

import argparse
import ast
import email
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.error
import urllib.parse
import zipfile
from collections import Counter
from collections.abc import Callable, Sequence
from importlib.util import resolve_name
from pathlib import Path
from typing import Any

try:
    from scripts import pypi_release_preflight, tighten_dependencies
except ImportError:
    import pypi_release_preflight  # type: ignore[no-redef,import-not-found]
    import tighten_dependencies  # type: ignore[no-redef,import-not-found]

ROOT = Path(__file__).parent.parent.resolve()
PACKAGES_DIR = ROOT / "packages"
MANIFEST_PATH = ROOT / ".release-please-manifest.json"
UV_LOCK_PATH = ROOT / "uv.lock"
BUILD_CONSTRAINTS_PATH = ROOT / "build-constraints.txt"
REQUIRED_PYTHON_CLASSIFIERS = (
    "Programming Language :: Python :: 3.12",
    "Programming Language :: Python :: 3.13",
    "Programming Language :: Python :: 3.14",
)
TYPED_CLASSIFIER = "Typing :: Typed"
_HATCHLING_NAME_RE = re.compile(r"^hatchling(?![A-Za-z0-9._-])(.*)$", re.IGNORECASE)


def has_pinned_hatchling_bounds(build_system: dict[str, Any]) -> bool:
    """Return True when ``[build-system]`` uses ``hatchling.build`` with explicit version bounds."""
    if build_system.get("build-backend") != "hatchling.build":
        return False
    requires = build_system.get("requires")
    if not isinstance(requires, list):
        return False
    for raw_req in requires:
        if not isinstance(raw_req, str):
            continue
        spec_part = raw_req.split(";", 1)[0].strip()
        match = _HATCHLING_NAME_RE.match(spec_part)
        if match is None:
            continue
        version_spec = match.group(1).strip()
        if not version_spec:
            return False
        if "==" in version_spec or (
            any(op in version_spec for op in (">=", ">"))
            and any(op in version_spec for op in ("<=", "<"))
        ):
            return True
    return False


def _iter_expected_package_resources(pkg_path: Path, import_pkg: str) -> list[str]:
    """Return sorted non-Python resource paths relative to ``src/<import_pkg>``."""
    src_pkg_dir = pkg_path / "src" / import_pkg
    if not src_pkg_dir.is_dir():
        return []
    resources: list[str] = []
    for file_path in sorted(src_pkg_dir.rglob("*")):
        if not file_path.is_file():
            continue
        rel = file_path.relative_to(src_pkg_dir)
        if "__pycache__" in rel.parts or rel.name.startswith("."):
            continue
        if rel.suffix in {".py", ".pyc", ".pyo"}:
            continue
        resources.append(rel.as_posix())
    return resources


_CONSUMER_TYPING_CHECK = """from __future__ import annotations

import apache_airflow_providers_imednet
import imednet
import imednet_sinks
import imednet_tui
import imednet_workflows
from apache_airflow_providers_imednet import get_provider_info
from apache_airflow_providers_imednet.hooks import ImednetHook
from apache_airflow_providers_imednet.operators.export import ImednetExportOperator
from imednet import AsyncImednetSDK, Config, ImednetSDK
from imednet.models.records import Record
from imednet.models.studies import Study
from imednet_sinks.plugin import SinksNamespace, create_sinks
from imednet_tui.cli import setup_parser as setup_tui_parser
from imednet_workflows import DataExtractionWorkflow, StudySchemaInspector, UATWorkflow


def verify_typed_consumer(
    sdk: ImednetSDK,
    async_sdk: AsyncImednetSDK,
    cfg: Config,
) -> tuple[type[Study], type[Record], dict[str, object]]:
    info = get_provider_info()
    _ = (
        apache_airflow_providers_imednet,
        imednet,
        imednet_sinks,
        imednet_tui,
        imednet_workflows,
        ImednetHook,
        ImednetExportOperator,
        SinksNamespace,
        create_sinks,
        setup_tui_parser,
        DataExtractionWorkflow,
        StudySchemaInspector,
        UATWorkflow,
        sdk,
        async_sdk,
        cfg,
    )
    return Study, Record, info
"""


class ConsumptionValidationError(RuntimeError):
    """Raised when a package consumption scenario or manifest check fails."""


def run(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    print(f"Executing: {' '.join(cmd)}")
    return subprocess.run(list(cmd), check=True, capture_output=True, text=True, **kwargs)


def _resolve_uv() -> str:
    uv_bin = shutil.which("uv")
    if uv_bin is None:
        raise FileNotFoundError("Required tool 'uv' was not found on PATH.")
    return uv_bin


def _normalize_wheel_prefix(pkg_name: str) -> str:
    return re.sub(r"[-_.]+", "_", pkg_name).lower()


def verify_wheel_metadata(
    dist_dir: Path,
    packages_dir: Path = PACKAGES_DIR,
    *,
    require_classifiers: bool = True,
) -> None:
    """Verify built workspace wheels expose Markdown descriptions, MIT license, and Python 3.12-3.14 classifiers."""
    for _, pkg_name in discover_workspace_packages(packages_dir):
        wheel_path = _find_wheel_for_package(dist_dir, pkg_name)
        if wheel_path is None:
            raise ValueError(
                f"Missing built wheel for workspace package '{pkg_name}' in {dist_dir}"
            )

        with zipfile.ZipFile(wheel_path) as zf:
            meta_entries = [n for n in zf.namelist() if n.endswith(".dist-info/METADATA")]
            if len(meta_entries) != 1:
                raise ValueError(
                    f"Wheel '{wheel_path.name}' is missing .dist-info/METADATA (found {meta_entries})"
                )
            msg = email.message_from_bytes(zf.read(meta_entries[0]))

        content_type = (msg.get("Description-Content-Type") or "").split(";")[0].strip().lower()
        if content_type != "text/markdown":
            raise ValueError(
                f"Wheel '{wheel_path.name}' expected Description-Content-Type 'text/markdown', "
                f"got {msg.get('Description-Content-Type')!r}"
            )

        payload = msg.get_payload()
        if not isinstance(payload, str) or not payload.strip():
            raise ValueError(f"Wheel '{wheel_path.name}' has an empty METADATA description body")

        license_val = (msg.get("License-Expression") or msg.get("License") or "").strip()
        if license_val != "MIT":
            raise ValueError(
                f"Wheel '{wheel_path.name}' expected License-Expression 'MIT', got {license_val!r}"
            )

        if require_classifiers:
            classifiers = set(msg.get_all("Classifier", []))
            missing_classifiers = [c for c in REQUIRED_PYTHON_CLASSIFIERS if c not in classifiers]
            if missing_classifiers:
                raise ValueError(
                    f"Wheel '{wheel_path.name}' is missing classifiers: {missing_classifiers}"
                )
        print(
            f"Verified wheel METADATA for {wheel_path.name} "
            f"(license={license_val}, content_type={content_type}, body_chars={len(payload.strip())})."
        )


def validate_wheel_metadata(dist_dir: Path, packages_dir: Path = PACKAGES_DIR) -> None:
    """Verify every built wheel in dist_dir declares License/License-Expression, text/markdown, and a non-empty body."""
    if not any(dist_dir.glob("*.whl")):
        raise ValueError(f"No built wheels (.whl) found in {dist_dir}")
    verify_wheel_metadata(dist_dir, packages_dir=packages_dir, require_classifiers=False)


def build_wheels(dist_dir: Path, packages_dir: Path = PACKAGES_DIR) -> None:
    uv_bin = _resolve_uv()
    if dist_dir.exists():
        shutil.rmtree(dist_dir)
    dist_dir.mkdir(parents=True)

    for pkg_path, _ in discover_workspace_packages(packages_dir):
        _build_single_wheel(uv_bin, pkg_path, dist_dir)

    verify_wheel_metadata(dist_dir, packages_dir=packages_dir)
    verify_wheel_py_typed(dist_dir, packages_dir=packages_dir)


def discover_workspace_packages(packages_dir: Path = PACKAGES_DIR) -> list[tuple[Path, str]]:
    """Return sorted ``(package_dir, project_name)`` pairs for all workspace packages."""
    discovered: list[tuple[Path, str]] = []
    for pkg_path in sorted(packages_dir.iterdir()):
        manifest = pkg_path / "pyproject.toml"
        if pkg_path.is_dir() and manifest.exists():
            data = tomllib.loads(manifest.read_text(encoding="utf-8"))
            pkg_name = data["project"]["name"]
            discovered.append((pkg_path, pkg_name))
    return discovered


def discover_workspace_import_packages(
    packages_dir: Path = PACKAGES_DIR,
) -> list[tuple[Path, str, str]]:
    """Return sorted ``(package_dir, project_name, import_package)`` tuples for workspace packages."""
    discovered: list[tuple[Path, str, str]] = []
    for pkg_path, pkg_name in discover_workspace_packages(packages_dir):
        data = tomllib.loads((pkg_path / "pyproject.toml").read_text(encoding="utf-8"))
        wheel_pkgs = (
            data.get("tool", {})
            .get("hatch", {})
            .get("build", {})
            .get("targets", {})
            .get("wheel", {})
            .get("packages", [])
        )
        if wheel_pkgs:
            import_pkg = Path(wheel_pkgs[0]).name
        else:
            src_dir = pkg_path / "src"
            src_pkgs = (
                sorted(
                    p.name
                    for p in src_dir.iterdir()
                    if p.is_dir() and (p / "__init__.py").is_file()
                )
                if src_dir.is_dir()
                else []
            )
            import_pkg = src_pkgs[0] if src_pkgs else _normalize_wheel_prefix(pkg_name)
        discovered.append((pkg_path, pkg_name, import_pkg))
    return discovered


def verify_wheel_py_typed(
    dist_dir: Path,
    packages_dir: Path = PACKAGES_DIR,
) -> None:
    """Verify every built workspace wheel embeds PEP 561 ``py.typed`` and ``Typing :: Typed``."""
    for pkg_path, pkg_name, import_pkg in discover_workspace_import_packages(packages_dir):
        wheel_path = _find_wheel_for_package(dist_dir, pkg_name)
        if wheel_path is None:
            raise ConsumptionValidationError(
                f"Missing built wheel for workspace package '{pkg_name}' in {dist_dir}"
            )

        expected_marker = f"{import_pkg}/py.typed"
        expected_resources = [
            f"{import_pkg}/{res_rel}"
            for res_rel in _iter_expected_package_resources(pkg_path, import_pkg)
        ]
        with zipfile.ZipFile(wheel_path) as zf:
            names = set(zf.namelist())
            if expected_marker not in names:
                raise ConsumptionValidationError(
                    f"Wheel '{wheel_path.name}' is missing PEP 561 marker '{expected_marker}'"
                )
            missing_resources = [res for res in expected_resources if res not in names]
            if missing_resources:
                raise ConsumptionValidationError(
                    f"Wheel '{wheel_path.name}' is missing package resources: {missing_resources}"
                )
            meta_entries = [n for n in zf.namelist() if n.endswith(".dist-info/METADATA")]
            if len(meta_entries) != 1:
                raise ConsumptionValidationError(
                    f"Wheel '{wheel_path.name}' is missing .dist-info/METADATA (found {meta_entries})"
                )
            msg = email.message_from_bytes(zf.read(meta_entries[0]))

        classifiers = set(msg.get_all("Classifier", []))
        if TYPED_CLASSIFIER not in classifiers:
            raise ConsumptionValidationError(
                f"Wheel '{wheel_path.name}' is missing classifier {TYPED_CLASSIFIER!r}"
            )
        print(f"Verified PEP 561 py.typed marker in {wheel_path.name} ({expected_marker}).")


_SEMVER_TUPLE_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def _parse_semver_tuple(version_str: str) -> tuple[int, int, int] | None:
    match = _SEMVER_TUPLE_RE.fullmatch(version_str.strip())
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _read_wheel_email_metadata(wheel_path: Path) -> email.message.Message:
    with zipfile.ZipFile(wheel_path) as zf:
        meta_entries = [n for n in zf.namelist() if n.endswith(".dist-info/METADATA")]
        if len(meta_entries) != 1:
            raise ConsumptionValidationError(
                f"Wheel '{wheel_path.name}' is missing .dist-info/METADATA (found {meta_entries})"
            )
        return email.message_from_bytes(zf.read(meta_entries[0]))


def load_core_sources_from_wheel(wheel_path: Path) -> dict[str, str]:
    """Load ``imednet`` Python module sources from a built ``imednet`` wheel."""
    sources: dict[str, str] = {}
    with zipfile.ZipFile(wheel_path) as zf:
        for entry in zf.namelist():
            if not entry.endswith(".py") or not (
                entry.startswith("imednet/") or entry == "imednet.py"
            ):
                continue
            parts = list(Path(entry).with_suffix("").parts)
            if parts[-1] == "__init__":
                parts = parts[:-1]
            if parts:
                sources[".".join(parts)] = zf.read(entry).decode("utf-8")
    return sources


def load_core_sources_from_dir(core_src_dir: Path) -> dict[str, str]:
    """Load ``imednet`` Python module sources from ``packages/core/src``."""
    imednet_pkg = core_src_dir / "imednet" if (core_src_dir / "imednet").is_dir() else core_src_dir
    base_parent = imednet_pkg.parent
    sources: dict[str, str] = {}
    for py_path in sorted(imednet_pkg.rglob("*.py")):
        rel = py_path.relative_to(base_parent).with_suffix("")
        parts = list(rel.parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        if parts:
            sources[".".join(parts)] = py_path.read_text(encoding="utf-8")
    return sources


def _git_tag_exists(tag: str, repo_root: Path = ROOT) -> bool:
    git_bin = shutil.which("git")
    if git_bin is None or not (repo_root / ".git").exists():
        return False
    proc = subprocess.run(
        [git_bin, "rev-parse", "-q", "--verify", f"refs/tags/{tag}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


def _list_git_tags(repo_root: Path = ROOT) -> set[str]:
    git_bin = shutil.which("git")
    if git_bin is None or not (repo_root / ".git").exists():
        return set()
    proc = subprocess.run(
        [git_bin, "tag", "-l"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return set()
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}


def load_core_sources_from_git_ref(ref: str, repo_root: Path = ROOT) -> dict[str, str]:
    """Load ``imednet`` Python module sources from *ref* via ``git archive``."""
    git_bin = shutil.which("git")
    if git_bin is None:
        raise ConsumptionValidationError("Required tool 'git' was not found on PATH.")
    try:
        proc = subprocess.run(
            [git_bin, "archive", ref, "packages/core/src/imednet"],
            cwd=repo_root,
            capture_output=True,
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr.decode("utf-8", errors="replace") if exc.stderr else ""
        raise ConsumptionValidationError(
            f"Unable to read 'packages/core/src/imednet' from git ref '{ref}': {stderr.strip()}"
        ) from exc

    sources: dict[str, str] = {}
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tf:
        for member in tf.getmembers():
            if not member.isfile() or not member.name.endswith(".py"):
                continue
            extracted = tf.extractfile(member)
            if extracted is None:
                continue
            rel_parts = Path(member.name).parts
            try:
                imednet_idx = rel_parts.index("imednet")
            except ValueError:
                continue
            mod_parts = list(Path(*rel_parts[imednet_idx:]).with_suffix("").parts)
            if mod_parts[-1] == "__init__":
                mod_parts = mod_parts[:-1]
            if mod_parts:
                sources[".".join(mod_parts)] = extracted.read().decode("utf-8")
    if not sources:
        raise ConsumptionValidationError(
            f"Git ref '{ref}' contains no Python modules under packages/core/src/imednet."
        )
    return sources


def _is_type_checking_guard(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def build_spi_export_resolver(
    core_sources: dict[str, str],
) -> Callable[[str], set[str] | None]:
    """Build a memoized AST resolver mapping ``imednet.*`` modules to runtime-exported symbols."""
    cache: dict[str, set[str] | None] = {}
    spi_aliases: dict[str, str] = {}

    spi_init_src = core_sources.get("imednet.spi")
    if spi_init_src is not None:
        spi_tree = ast.parse(spi_init_src, filename="imednet/spi/__init__.py")
        for node in spi_tree.body:
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any(
                    isinstance(t, ast.Name) and t.id == "_LAZY_SUBMODULES" for t in targets
                ) and isinstance(node.value, ast.Dict):
                    for k, v in zip(node.value.keys, node.value.values, strict=False):
                        if (
                            isinstance(k, ast.Constant)
                            and isinstance(k.value, str)
                            and isinstance(v, ast.Constant)
                            and isinstance(v.value, str)
                        ):
                            spi_aliases[f"imednet.spi.{k.value}"] = v.value
        for helper_name, target_mod in (
            ("export", "imednet.integrations.export"),
            ("async_export", "imednet.integrations.async_export"),
        ):
            if helper_name in spi_init_src and target_mod in core_sources:
                spi_aliases.setdefault(f"imednet.spi.{helper_name}", target_mod)

    def resolve_exports(mod_name: str, _seen: frozenset[str] = frozenset()) -> set[str] | None:
        canonical_mod = spi_aliases.get(mod_name, mod_name)
        if canonical_mod in cache:
            return cache[canonical_mod]
        src = core_sources.get(canonical_mod)
        if src is None:
            return None
        if canonical_mod in _seen:
            return set()
        next_seen = _seen | {canonical_mod}

        tree = ast.parse(src, filename=canonical_mod)
        is_pkg = any(k.startswith(canonical_mod + ".") for k in core_sources)
        base_pkg = canonical_mod if is_pkg else canonical_mod.rsplit(".", 1)[0]

        exports: set[str] = set()
        has_getattr = False
        lazy_map: dict[str, tuple[str, str | None]] = {}
        string_sets: dict[str, set[str]] = {}
        import_aliases: dict[str, str] = {}

        def walk_runtime_stmts(stmts: Sequence[ast.stmt]) -> None:
            nonlocal has_getattr
            for stmt in stmts:
                if isinstance(stmt, ast.If):
                    if _is_type_checking_guard(stmt.test):
                        walk_runtime_stmts(stmt.orelse)
                    elif (
                        isinstance(stmt.test, ast.UnaryOp)
                        and isinstance(stmt.test.op, ast.Not)
                        and _is_type_checking_guard(stmt.test.operand)
                    ):
                        walk_runtime_stmts(stmt.body)
                    else:
                        walk_runtime_stmts(stmt.body)
                        walk_runtime_stmts(stmt.orelse)
                elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    if stmt.name == "__getattr__":
                        has_getattr = True
                    else:
                        exports.add(stmt.name)
                elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                    targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                    val = stmt.value
                    for target in targets:
                        if not isinstance(target, ast.Name):
                            continue
                        exports.add(target.id)
                        if target.id in ("_LAZY_ATTRS", "_LAZY_SUBMODULES") and isinstance(
                            val, ast.Dict
                        ):
                            for k, v in zip(val.keys, val.values, strict=False):
                                if isinstance(k, ast.Constant) and isinstance(k.value, str):
                                    if (
                                        isinstance(v, ast.Tuple)
                                        and len(v.elts) == 2
                                        and isinstance(v.elts[0], ast.Constant)
                                        and isinstance(v.elts[0].value, str)
                                        and isinstance(v.elts[1], ast.Constant)
                                        and isinstance(v.elts[1].value, str)
                                    ):
                                        lazy_map[k.value] = (
                                            v.elts[0].value,
                                            v.elts[1].value,
                                        )
                                    elif isinstance(v, ast.Constant) and isinstance(v.value, str):
                                        lazy_map[k.value] = (v.value, None)
                        elif target.id == "_MODULE_EXPORTS" and isinstance(val, ast.Dict):
                            for k, v in zip(val.keys, val.values, strict=False):
                                if (
                                    isinstance(k, ast.Constant)
                                    and isinstance(k.value, str)
                                    and isinstance(v, (ast.Tuple, ast.List))
                                ):
                                    for elt in v.elts:
                                        if isinstance(elt, ast.Constant) and isinstance(
                                            elt.value, str
                                        ):
                                            lazy_map[elt.value] = (k.value, elt.value)

                        elts: Sequence[ast.expr] | None = None
                        if isinstance(val, (ast.List, ast.Tuple, ast.Set)):
                            elts = val.elts
                        elif (
                            isinstance(val, ast.Call)
                            and val.args
                            and isinstance(val.args[0], (ast.List, ast.Tuple, ast.Set))
                        ):
                            elts = val.args[0].elts
                        if elts is not None and all(
                            isinstance(e, ast.Constant) and isinstance(e.value, str) for e in elts
                        ):
                            string_sets[target.id] = {
                                str(e.value) for e in elts if isinstance(e, ast.Constant)
                            }
                elif isinstance(stmt, ast.Import):
                    for alias in stmt.names:
                        local = alias.asname or alias.name.split(".", 1)[0]
                        exports.add(local)
                        import_aliases[local] = alias.name
                elif isinstance(stmt, ast.ImportFrom):
                    target_mod = stmt.module or ""
                    if stmt.level:
                        target_mod = resolve_name("." * stmt.level + target_mod, base_pkg)
                    for alias in stmt.names:
                        if alias.name == "*":
                            sub_exports = resolve_exports(target_mod, next_seen)
                            if sub_exports is not None:
                                exports.update(sub_exports)
                        else:
                            local = alias.asname or alias.name
                            exports.add(local)
                            if target_mod:
                                import_aliases[local] = f"{target_mod}.{alias.name}"

        walk_runtime_stmts(tree.body)

        for attr_name, (target_mod, target_sym) in lazy_map.items():
            target_exports = resolve_exports(target_mod, next_seen)
            if target_exports is not None and (target_sym is None or target_sym in target_exports):
                exports.add(attr_name)

        if has_getattr:
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and node.name == "__getattr__":
                    for sub in ast.walk(node):
                        if (
                            isinstance(sub, ast.Compare)
                            and isinstance(sub.left, ast.Name)
                            and sub.left.id == "name"
                        ):
                            for comp in sub.comparators:
                                if isinstance(comp, ast.Constant) and isinstance(comp.value, str):
                                    exports.add(comp.value)
                                elif isinstance(comp, (ast.Tuple, ast.List, ast.Set)):
                                    for elt in comp.elts:
                                        if isinstance(elt, ast.Constant) and isinstance(
                                            elt.value, str
                                        ):
                                            exports.add(elt.value)
                                elif isinstance(comp, ast.Name) and comp.id in string_sets:
                                    exports.update(string_sets[comp.id])
                                elif (
                                    isinstance(comp, ast.Attribute)
                                    and comp.attr == "__all__"
                                    and isinstance(comp.value, ast.Name)
                                ):
                                    target_m = import_aliases.get(comp.value.id)
                                    if target_m:
                                        sub_exports = resolve_exports(target_m, next_seen)
                                        if sub_exports is not None:
                                            exports.update(sub_exports)

        cache[canonical_mod] = exports
        return exports

    return resolve_exports


def extract_spi_imports_from_source(
    source: str,
    filename: str,
) -> list[tuple[str, str, str | None, bool]]:
    """Extract ``(filename, spi_module, symbol_or_None, is_attribute_lookup)`` references from an extension file."""
    tree = ast.parse(source, filename=filename)
    extracted: list[tuple[str, str, str | None, bool]] = []
    module_aliases: dict[str, str] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "imednet.spi" or alias.name.startswith("imednet.spi."):
                    extracted.append((filename, alias.name, None, False))
                    module_aliases[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.module == "imednet.spi" or node.module.startswith("imednet.spi."):
                for alias in node.names:
                    extracted.append((filename, node.module, alias.name, False))
                    if node.module == "imednet.spi" and alias.name != "*":
                        module_aliases[alias.asname or alias.name] = f"imednet.spi.{alias.name}"
        elif (
            isinstance(node, ast.Tuple)
            and len(node.elts) == 2
            and isinstance(node.elts[0], ast.Constant)
            and isinstance(node.elts[0].value, str)
            and isinstance(node.elts[1], ast.Constant)
            and isinstance(node.elts[1].value, str)
        ):
            mod_str = node.elts[0].value
            sym_str = node.elts[1].value
            if (
                mod_str == "imednet.spi" or mod_str.startswith("imednet.spi.")
            ) and sym_str.isidentifier():
                extracted.append((filename, mod_str, sym_str, False))

    if module_aliases:
        sorted_alias_keys = sorted(module_aliases, key=len, reverse=True)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute):
                continue
            parts = [node.attr]
            curr: ast.expr = node.value
            while isinstance(curr, ast.Attribute):
                parts.append(curr.attr)
                curr = curr.value
            if not isinstance(curr, ast.Name):
                continue
            parts.append(curr.id)
            dotted = ".".join(reversed(parts))
            for alias_key in sorted_alias_keys:
                if dotted.startswith(alias_key + "."):
                    rest_parts = dotted[len(alias_key) + 1 :].split(".")
                    base_mod = module_aliases[alias_key]
                    extracted.append((filename, base_mod, rest_parts[0], True))
                    if len(rest_parts) >= 2 and base_mod == "imednet.spi":
                        extracted.append(
                            (filename, f"{base_mod}.{rest_parts[0]}", rest_parts[1], True)
                        )
                    break

    return extracted


def extract_wheel_spi_imports(wheel_path: Path) -> list[tuple[str, str, str | None, bool]]:
    """Extract all ``imednet.spi`` AST imports across packaged ``.py`` files in *wheel_path*."""
    collected: list[tuple[str, str, str | None, bool]] = []
    with zipfile.ZipFile(wheel_path) as zf:
        for entry in sorted(zf.namelist()):
            if not entry.endswith(".py") or ".dist-info/" in entry:
                continue
            source = zf.read(entry).decode("utf-8")
            collected.extend(extract_spi_imports_from_source(source, f"{wheel_path.name}:{entry}"))
    return collected


def _extract_imednet_lower_bound(wheel_path: Path) -> str | None:
    """Return the declared ``imednet`` lower bound (without ``>=``) from *wheel_path*, or ``None`` if not dependent."""
    msg = _read_wheel_email_metadata(wheel_path)
    pkg_name = tighten_dependencies.normalize_package_name(msg.get("Name") or "")
    if pkg_name == "imednet":
        return None

    requires_dist = msg.get_all("Requires-Dist", []) or []
    lower_bounds: set[str] = set()
    saw_imednet = False

    for raw_req in requires_dist:
        norm_name, clauses, _, is_direct_url = tighten_dependencies.parse_requires_dist_entry(
            raw_req
        )
        if norm_name != "imednet":
            continue
        saw_imednet = True
        if is_direct_url:
            raise ConsumptionValidationError(
                f"Wheel '{wheel_path.name}' declares a direct URL dependency for 'imednet': {raw_req!r}"
            )
        ge_clauses = [c[2:] for c in clauses if c.startswith(">=")]
        eq_clauses = [
            c[2:]
            for c in clauses
            if c.startswith("==") and not c.startswith("===") and "*" not in c
        ]
        if len(ge_clauses) + len(eq_clauses) != 1:
            raise ConsumptionValidationError(
                f"Wheel '{wheel_path.name}' must declare an exact '>=' lower bound for 'imednet' "
                f"(got Requires-Dist {raw_req!r})"
            )
        lower_bounds.add(ge_clauses[0] if ge_clauses else eq_clauses[0])

    if not saw_imednet:
        return None
    if len(lower_bounds) > 1:
        raise ConsumptionValidationError(
            f"Wheel '{wheel_path.name}' declares conflicting 'imednet' lower bounds: "
            f"{sorted(lower_bounds)}"
        )
    return next(iter(lower_bounds))


def _resolve_core_sources_for_lower_bound(
    lower_bound: str,
    dist_dir: Path,
    *,
    packages_dir: Path = PACKAGES_DIR,
    repo_root: Path = ROOT,
    require_core_tag: bool = False,
) -> tuple[str, dict[str, str]]:
    """Resolve ``(source_label, module_sources)`` for ``imednet`` at *lower_bound*."""
    tag_name = f"imednet-v{lower_bound}"
    if require_core_tag:
        if not _git_tag_exists(tag_name, repo_root):
            raise ConsumptionValidationError(
                f"Core package is not co-releasing and git tag '{tag_name}' does not exist in "
                f"{repo_root}; cannot validate extension SPI compatibility against unreleased "
                f"imednet>={lower_bound}."
            )
        return f"git tag {tag_name}", load_core_sources_from_git_ref(tag_name, repo_root)

    core_wheel = _find_wheel_for_package(dist_dir, "imednet")
    if core_wheel is not None:
        core_wheel_ver = (_read_wheel_email_metadata(core_wheel).get("Version") or "").strip()
        if core_wheel_ver == lower_bound:
            return f"wheel {core_wheel.name}", load_core_sources_from_wheel(core_wheel)

    core_pyproject = packages_dir / "core" / "pyproject.toml"
    core_src = packages_dir / "core" / "src"
    if core_pyproject.is_file() and core_src.is_dir():
        core_data = tomllib.loads(core_pyproject.read_text(encoding="utf-8"))
        core_ver = str(core_data.get("project", {}).get("version", "")).strip()
        if core_ver == lower_bound:
            return f"workspace packages/core ({core_ver})", load_core_sources_from_dir(core_src)

    if _git_tag_exists(tag_name, repo_root):
        return f"git tag {tag_name}", load_core_sources_from_git_ref(tag_name, repo_root)

    raise ConsumptionValidationError(
        f"Cannot resolve imednet=={lower_bound} from built wheels in {dist_dir}, "
        f"workspace {packages_dir / 'core'}, or git tag '{tag_name}'."
    )


def _check_spi_reference(
    location: str,
    mod_name: str,
    sym_name: str | None,
    resolve_exports: Callable[[str], set[str] | None],
    *,
    allow_parent_symbol_fallback: bool = False,
) -> str | None:
    mod_exports = resolve_exports(mod_name)
    if mod_exports is None:
        if allow_parent_symbol_fallback and sym_name is not None and "." in mod_name:
            parent_mod, candidate_sym = mod_name.rsplit(".", 1)
            if parent_mod == "imednet.spi" or parent_mod.startswith("imednet.spi."):
                parent_exports = resolve_exports(parent_mod)
                if parent_exports is not None and candidate_sym in parent_exports:
                    return None
        return f"{location}: missing module '{mod_name}'"
    if sym_name is None or sym_name == "*":
        return None
    if sym_name not in mod_exports and resolve_exports(f"{mod_name}.{sym_name}") is None:
        return f"{location}: missing '{sym_name}' in '{mod_name}'"
    return None


def verify_wheel_spi_compatibility(
    dist_dir: Path,
    *,
    packages_dir: Path = PACKAGES_DIR,
    repo_root: Path = ROOT,
    require_core_tag: bool = False,
    wheel_paths: Sequence[Path] | None = None,
) -> None:
    """Verify every built extension/provider wheel's ``imednet.spi`` AST imports resolve against its declared ``imednet`` lower bound."""
    candidates = list(wheel_paths) if wheel_paths is not None else sorted(dist_dir.glob("*.whl"))
    if not candidates:
        raise ConsumptionValidationError(f"No built wheels (.whl) found in {dist_dir}")

    resolver_cache: dict[tuple[str, bool], tuple[str, Callable[[str], set[str] | None]]] = {}

    for wheel_path in candidates:
        lower_bound = _extract_imednet_lower_bound(wheel_path)
        if lower_bound is None:
            continue

        cache_key = (lower_bound, require_core_tag)
        if cache_key not in resolver_cache:
            label, core_sources = _resolve_core_sources_for_lower_bound(
                lower_bound,
                dist_dir,
                packages_dir=packages_dir,
                repo_root=repo_root,
                require_core_tag=require_core_tag,
            )
            resolver_cache[cache_key] = (label, build_spi_export_resolver(core_sources))

        source_label, resolve_exports = resolver_cache[cache_key]
        spi_imports = extract_wheel_spi_imports(wheel_path)

        missing = [
            err
            for location, mod_name, sym_name, is_attr_lookup in spi_imports
            if (
                err := _check_spi_reference(
                    location,
                    mod_name,
                    sym_name,
                    resolve_exports,
                    allow_parent_symbol_fallback=is_attr_lookup,
                )
            )
            is not None
        ]

        if missing:
            preview = "\n  - ".join(sorted(set(missing))[:15])
            total_missing = len(set(missing))
            raise ConsumptionValidationError(
                f"Wheel '{wheel_path.name}' declares 'imednet>={lower_bound}', but "
                f"{total_missing} imported imednet.spi symbol(s) are missing in {source_label}:\n"
                f"  - {preview}"
            )
        print(
            f"Verified {len(spi_imports)} imednet.spi AST import reference(s) in "
            f"{wheel_path.name} against imednet>={lower_bound} ({source_label})."
        )


def _build_tagged_plugin_wheel(
    uv_bin: str,
    tag: str,
    pkg_folder: str,
    out_dir: Path,
    repo_root: Path,
) -> Path:
    """Extract *pkg_folder* at *tag*, tighten internal bounds using the tag's manifest, and build a wheel."""
    git_bin = shutil.which("git")
    if git_bin is None:
        raise ConsumptionValidationError("Required tool 'git' was not found on PATH.")

    with tempfile.TemporaryDirectory(prefix="imednet-tag-src-") as tmp_src:
        src_root = Path(tmp_src)
        proc = subprocess.run(
            [git_bin, "archive", tag, ".release-please-manifest.json", "packages"],
            cwd=repo_root,
            capture_output=True,
            check=True,
        )
        with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tf:
            tf.extractall(path=src_root, filter="data")

        tag_manifest = src_root / ".release-please-manifest.json"
        if tag_manifest.is_file():
            tag_tightener_proc = subprocess.run(
                [git_bin, "show", f"{tag}:scripts/tighten_dependencies.py"],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
            if tag_tightener_proc.returncode == 0:
                tag_tightener = src_root / "scripts" / "tighten_dependencies.py"
                tag_tightener.parent.mkdir(parents=True, exist_ok=True)
                tag_tightener.write_text(tag_tightener_proc.stdout, encoding="utf-8")
                run([sys.executable, str(tag_tightener), "--rewrite"], cwd=src_root)
            else:
                tag_internal = tighten_dependencies.get_internal_packages(tag_manifest)
                target_pyproject = src_root / pkg_folder / "pyproject.toml"
                if target_pyproject.is_file():
                    tighten_dependencies.tighten_file(target_pyproject, tag_internal)

        pkg_dir = src_root / pkg_folder
        _build_single_wheel(uv_bin, pkg_dir, out_dir)
        data = tomllib.loads((pkg_dir / "pyproject.toml").read_text(encoding="utf-8"))
        built = _find_wheel_for_package(out_dir, data["project"]["name"])
        if built is None:
            raise ConsumptionValidationError(
                f"Failed to build wheel for published tag '{tag}' ({pkg_folder})"
            )
        return built


def _resolve_pypi_base_url(pypi_base_url: str | None) -> str:
    """Resolve the effective PyPI base URL from argument, environment, or default."""
    return (
        pypi_base_url
        or os.environ.get("PYPI_BASE_URL")
        or pypi_release_preflight.DEFAULT_PYPI_BASE_URL
    )


def _extract_tagged_plugin_spi_imports(
    tag: str,
    pkg_folder: str,
    repo_root: Path,
) -> list[tuple[str, str, str | None, bool]]:
    """Extract ``imednet.spi`` AST imports directly from *pkg_folder* at git *tag*."""
    git_bin = shutil.which("git")
    if git_bin is None:
        raise ConsumptionValidationError("Required tool 'git' was not found on PATH.")

    archive_proc = subprocess.run(
        [git_bin, "archive", tag, f"{pkg_folder}/src"],
        cwd=repo_root,
        capture_output=True,
        check=False,
    )
    if archive_proc.returncode != 0:
        archive_proc = subprocess.run(
            [git_bin, "archive", tag, pkg_folder],
            cwd=repo_root,
            capture_output=True,
            check=False,
        )
    if archive_proc.returncode != 0:
        stderr = (
            archive_proc.stderr.decode("utf-8", errors="replace") if archive_proc.stderr else ""
        )
        raise ConsumptionValidationError(
            f"Unable to read '{pkg_folder}' from git tag '{tag}': {stderr.strip()}"
        )

    collected: list[tuple[str, str, str | None, bool]] = []
    saw_python_module = False
    with tarfile.open(fileobj=io.BytesIO(archive_proc.stdout)) as tf:
        for member in sorted(tf.getmembers(), key=lambda m: m.name):
            if not member.isfile() or not member.name.endswith(".py"):
                continue
            extracted = tf.extractfile(member)
            if extracted is None:
                continue
            saw_python_module = True
            source = extracted.read().decode("utf-8")
            collected.extend(extract_spi_imports_from_source(source, f"{tag}:{member.name}"))

    if not saw_python_module:
        raise ConsumptionValidationError(
            f"Git tag '{tag}' contains no Python modules under '{pkg_folder}'."
        )
    return collected


def verify_published_plugin_tags_against_core(
    core_wheel: Path,
    *,
    repo_root: Path = ROOT,
    manifest_path: Path = MANIFEST_PATH,
    packages_dir: Path = PACKAGES_DIR,
    uv_lock_path: Path = UV_LOCK_PATH,
    pypi_base_url: str | None = None,
    pypi_status_checker: Callable[[str], int] | None = None,
) -> None:
    """Verify unchanged companion plugin tags against ``HEAD`` ``core`` with PyPI publication checks."""
    if not manifest_path.is_file():
        return
    git_tags = _list_git_tags(repo_root)
    if not git_tags:
        return

    core_ver_str = (_read_wheel_email_metadata(core_wheel).get("Version") or "").strip()
    core_ver = _parse_semver_tuple(core_ver_str)
    if core_ver is None:
        return

    prior_core_tags = [
        parsed
        for tag in git_tags
        if tag.startswith("imednet-v")
        and (parsed := _parse_semver_tuple(tag[len("imednet-v") :])) is not None
        and parsed < core_ver
    ]
    if not prior_core_tags:
        return
    latest_prior_core = max(prior_core_tags)
    core_bumped_minor = (latest_prior_core[0], latest_prior_core[1]) < (
        core_ver[0],
        core_ver[1],
    )
    if not core_bumped_minor:
        return

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    discovered = discover_workspace_import_packages(packages_dir)

    unchanged_published: list[tuple[str, str, str, str, str]] = []
    git_bin = shutil.which("git")
    for pkg_path, pkg_name, import_pkg in discovered:
        if pkg_name == "imednet":
            continue
        pkg_folder = f"packages/{pkg_path.name}"
        manifest_ver = manifest.get(pkg_folder)
        if not manifest_ver:
            continue
        plugin_tag = f"{pkg_name}-v{manifest_ver}"
        if plugin_tag not in git_tags:
            continue

        if git_bin is not None:
            tag_manifest_proc = subprocess.run(
                [git_bin, "show", f"{plugin_tag}:.release-please-manifest.json"],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
            if tag_manifest_proc.returncode == 0:
                tag_manifest_data = json.loads(tag_manifest_proc.stdout)
                if tag_manifest_data.get("packages/core") == core_ver_str:
                    continue

        unchanged_published.append(
            (pkg_folder, pkg_name, import_pkg, str(manifest_ver), plugin_tag)
        )

    if not unchanged_published:
        return

    effective_pypi_base_url = _resolve_pypi_base_url(pypi_base_url).rstrip("/")
    status_checker = (
        pypi_status_checker
        if pypi_status_checker is not None
        else pypi_release_preflight.query_http_status
    )

    uv_bin: str | None = None
    head_core_sources = load_core_sources_from_wheel(core_wheel)
    resolve_head_exports = build_spi_export_resolver(head_core_sources)

    for pkg_folder, pkg_name, import_pkg, manifest_ver, plugin_tag in unchanged_published:
        quoted_name = urllib.parse.quote(pkg_name, safe="")
        quoted_version = urllib.parse.quote(manifest_ver, safe="")
        release_url = f"{effective_pypi_base_url}/pypi/{quoted_name}/{quoted_version}/json"
        try:
            pypi_status = status_checker(release_url)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise ConsumptionValidationError(
                f"Failed to verify PyPI publication status for plugin tag '{plugin_tag}' "
                f"({pkg_name}=={manifest_ver}) at {release_url}: {exc}"
            ) from exc

        if pypi_status == 404:
            spi_imports = _extract_tagged_plugin_spi_imports(plugin_tag, pkg_folder, repo_root)
            for location, mod_name, sym_name, is_attr_lookup in spi_imports:
                err = _check_spi_reference(
                    location,
                    mod_name,
                    sym_name,
                    resolve_head_exports,
                    allow_parent_symbol_fallback=is_attr_lookup,
                )
                if err is not None:
                    raise ConsumptionValidationError(
                        f"Unpublished plugin tag '{plugin_tag}' fails imednet.spi compatibility "
                        f"against HEAD imednet=={core_ver_str}: {err}"
                    )
            print(
                f"WARNING: plugin tag '{plugin_tag}' ({pkg_name}=={manifest_ver}) is not "
                f"published on PyPI ({release_url} returned HTTP 404); verified "
                f"{len(spi_imports)} imednet.spi AST import reference(s) against HEAD "
                f"imednet=={core_ver_str} and skipping historical wheel installation.",
                file=sys.stderr,
            )
            continue

        if pypi_status != 200:
            raise ConsumptionValidationError(
                f"Unexpected HTTP status {pypi_status} from PyPI metadata endpoint {release_url} "
                f"while verifying plugin tag '{plugin_tag}' ({pkg_name}=={manifest_ver})."
            )

        if uv_bin is None:
            uv_bin = _resolve_uv()

        print(
            f"Verifying published plugin tag '{plugin_tag}' compatibility against "
            f"HEAD imednet=={core_ver_str}..."
        )
        with tempfile.TemporaryDirectory(prefix="imednet-tag-compat-") as tmpdir:
            tmp_path = Path(tmpdir)
            wheels_dir = tmp_path / "wheels"
            wheels_dir.mkdir()
            staged_core = wheels_dir / core_wheel.name
            shutil.copy2(core_wheel, staged_core)
            pkg_wheel_prefix = _normalize_wheel_prefix(pkg_name) + "-"
            for sibling_whl in core_wheel.parent.glob("*.whl"):
                if sibling_whl != core_wheel and not sibling_whl.name.lower().startswith(
                    pkg_wheel_prefix
                ):
                    shutil.copy2(sibling_whl, wheels_dir / sibling_whl.name)

            tagged_wheel = _build_tagged_plugin_wheel(
                uv_bin, plugin_tag, pkg_folder, wheels_dir, repo_root
            )

            for location, mod_name, sym_name, is_attr_lookup in extract_wheel_spi_imports(
                tagged_wheel
            ):
                err = _check_spi_reference(
                    location,
                    mod_name,
                    sym_name,
                    resolve_head_exports,
                    allow_parent_symbol_fallback=is_attr_lookup,
                )
                if err is not None:
                    raise ConsumptionValidationError(
                        f"Published plugin tag '{plugin_tag}' fails imednet.spi compatibility "
                        f"against HEAD imednet=={core_ver_str}: {err}"
                    )

            venv_dir = tmp_path / "venv"
            run([uv_bin, "venv", "--python", sys.executable, str(venv_dir)], cwd=tmpdir)
            python_bin = (
                venv_dir / "Scripts" / "python.exe"
                if os.name == "nt"
                else venv_dir / "bin" / "python"
            )

            constraints_file = tmp_path / "constraints.txt"
            constraints_file.write_text(
                f"imednet @ {staged_core.resolve().as_uri()}\n"
                f"{pkg_name} @ {tagged_wheel.resolve().as_uri()}\n",
                encoding="utf-8",
            )
            locked_constraints = _write_locked_registry_constraints(
                tmp_path / "locked-constraints.txt",
                {name for _, name, _ in discovered},
                uv_lock_path=uv_lock_path,
            )
            install_specs = [
                f"imednet @ {staged_core.resolve().as_uri()}",
                f"{pkg_name} @ {tagged_wheel.resolve().as_uri()}",
            ]
            try:
                _install_into_venv(
                    uv_bin,
                    python_bin,
                    wheels_dir,
                    constraints_file,
                    locked_constraints,
                    install_specs,
                    tmpdir,
                )
            except subprocess.CalledProcessError as exc:
                output = (exc.stdout or "") + (exc.stderr or "")
                raise ConsumptionValidationError(
                    f"Published plugin tag '{plugin_tag}' ({pkg_name}) cannot install cleanly "
                    f"against HEAD imednet=={core_ver_str} (PyPI skips existing versions; bump "
                    f"{pkg_folder} alongside incompatible or major core releases, or publish a "
                    f"transitional companion patch release if the tag still carries a legacy "
                    f"single-minor core upper bound):\n{output.strip()}"
                ) from exc

            clean_env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "MYPYPATH"}}
            run([str(python_bin), "-c", f"import {import_pkg}"], cwd=tmpdir, env=clean_env)
            print(
                f"Verified published tag '{plugin_tag}' installs and imports cleanly "
                f"against imednet=={core_ver_str}."
            )


def verify_release_distribution(
    wheel_dir: Path,
    *,
    package: str | None = None,
    releasing_packages: Sequence[str] | None = None,
    repo_root: Path = ROOT,
    packages_dir: Path = PACKAGES_DIR,
    manifest_path: Path = MANIFEST_PATH,
    uv_lock_path: Path = UV_LOCK_PATH,
    pypi_base_url: str | None = None,
    pypi_status_checker: Callable[[str], int] | None = None,
) -> None:
    """Validate built release wheel metadata, ``Requires-Dist`` bounds, and tag/SPI compatibility."""
    wheels = sorted(wheel_dir.glob("*.whl"))
    if not wheels:
        raise ConsumptionValidationError(f"No built wheels (.whl) found in {wheel_dir}")

    if manifest_path.is_file():
        internal_packages = tighten_dependencies.get_internal_packages(manifest_path)
        try:
            tighten_dependencies.verify_wheels(
                wheels, internal_packages, base_dir=manifest_path.parent
            )
        except ValueError as exc:
            raise ConsumptionValidationError(str(exc)) from exc

    releasing_set = set(releasing_packages) if releasing_packages is not None else None
    core_co_releasing = True if releasing_set is None else ("core" in releasing_set)

    if package is None or package != "core":
        verify_wheel_spi_compatibility(
            wheel_dir,
            packages_dir=packages_dir,
            repo_root=repo_root,
            require_core_tag=not core_co_releasing,
            wheel_paths=wheels,
        )

    if package in (None, "core"):
        core_wheel = _find_wheel_for_package(wheel_dir, "imednet")
        if core_wheel is not None:
            verify_published_plugin_tags_against_core(
                core_wheel,
                repo_root=repo_root,
                manifest_path=manifest_path,
                packages_dir=packages_dir,
                uv_lock_path=uv_lock_path,
                pypi_base_url=pypi_base_url,
                pypi_status_checker=pypi_status_checker,
            )


def collect_manifest_extras(packages_dir: Path = PACKAGES_DIR) -> dict[str, set[str]]:
    """Collect ``[project.optional-dependencies]`` group names keyed by package name."""
    extras_by_pkg: dict[str, set[str]] = {}
    for pkg_path, pkg_name in discover_workspace_packages(packages_dir):
        data = tomllib.loads((pkg_path / "pyproject.toml").read_text(encoding="utf-8"))
        opt_deps = data.get("project", {}).get("optional-dependencies", {})
        if opt_deps:
            extras_by_pkg[pkg_name] = set(opt_deps.keys())
    return extras_by_pkg


def _parse_single_extra_spec(install_items: Sequence[str]) -> tuple[str, str] | None:
    """Parse ``['pkg[extra]']`` into ``(pkg, extra)`` when installing a single extra."""
    if len(install_items) != 1:
        return None
    item = install_items[0].strip()
    match = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)\[([A-Za-z0-9._-]+)\]", item)
    if match is None:
        return None
    return match.group(1), match.group(2)


def _is_help_only_cmd(cmd: str) -> bool:
    tokens = cmd.strip().split()
    return bool(tokens) and tokens[0] == "imednet" and ("--help" in tokens or "-h" in tokens)


def verify_manifest_extra_coverage(
    scenarios: Sequence[dict[str, Any]],
    packages_dir: Path = PACKAGES_DIR,
) -> None:
    """Ensure every manifest optional-dependency group has an isolated scenario and smoke check."""
    manifest_extras = collect_manifest_extras(packages_dir)
    expected_pairs = {
        (pkg_name, extra_name)
        for pkg_name, extras in manifest_extras.items()
        for extra_name in extras
    }

    covered_pairs: dict[tuple[str, str], dict[str, Any]] = {}
    for scenario in scenarios:
        install_items = scenario.get("install", [])
        for item in install_items:
            if "[" in item and len(install_items) != 1:
                raise ConsumptionValidationError(
                    f"Scenario '{scenario['name']}' installs extra '{item}' alongside extra "
                    f"packages {list(install_items)}; extras must be validated in isolation."
                )

        parsed = _parse_single_extra_spec(install_items)
        if parsed is None:
            continue

        if parsed not in expected_pairs:
            raise ConsumptionValidationError(
                f"Scenario '{scenario['name']}' targets undeclared extra "
                f"'{parsed[0]}[{parsed[1]}]'."
            )

        smoke_checks = scenario.get("smoke", [])
        if not smoke_checks:
            raise ConsumptionValidationError(
                f"Scenario '{scenario['name']}' for '{parsed[0]}[{parsed[1]}]' has no smoke checks."
            )

        positive_non_help = [
            chk
            for chk in smoke_checks
            if not chk.get("expect_fail", False) and not _is_help_only_cmd(chk.get("cmd", ""))
        ]
        if not positive_non_help:
            raise ConsumptionValidationError(
                f"Scenario '{scenario['name']}' for '{parsed[0]}[{parsed[1]}]' "
                "must include at least one non-help module or entry-point import assertion."
            )

        covered_pairs[parsed] = scenario

    missing = sorted(expected_pairs - set(covered_pairs.keys()))
    if missing:
        formatted = ", ".join(f"{pkg}[{extra}]" for pkg, extra in missing)
        raise ConsumptionValidationError(
            f"Optional dependency groups missing isolated validation scenarios: {formatted}"
        )


def _matching_wheels_for_package(wheel_dir: Path, pkg_name: str) -> list[Path]:
    prefix = _normalize_wheel_prefix(pkg_name) + "-"
    return sorted(w for w in wheel_dir.glob("*.whl") if w.name.lower().startswith(prefix))


def _find_wheel_for_package(wheel_dir: Path, pkg_name: str) -> Path | None:
    matching = _matching_wheels_for_package(wheel_dir, pkg_name)
    return max(matching) if matching else None


def _matching_sdists_for_package(sdist_dir: Path, pkg_name: str) -> list[Path]:
    prefixes = {_normalize_wheel_prefix(pkg_name) + "-", pkg_name.lower() + "-"}
    return sorted(
        s
        for s in sdist_dir.glob("*.tar.gz")
        if any(s.name.lower().startswith(prefix) for prefix in prefixes)
    )


def _find_sdist_for_package(sdist_dir: Path, pkg_name: str) -> Path | None:
    matching = _matching_sdists_for_package(sdist_dir, pkg_name)
    return max(matching) if matching else None


def _build_single_wheel(
    uv_bin: str,
    pkg_path: Path,
    dist_dir: Path,
    *,
    build_constraints_path: Path | None = BUILD_CONSTRAINTS_PATH,
) -> None:
    print(f"Building wheel for {pkg_path.name}...")
    build_cmd = [
        uv_bin,
        "build",
        "--wheel",
        "--no-create-gitignore",
    ]
    if build_constraints_path is not None:
        build_cmd.extend(["--build-constraints", str(build_constraints_path.resolve())])
    build_cmd.extend(
        [
            "--out-dir",
            str(dist_dir),
            str(pkg_path),
        ]
    )
    try:
        run([*build_cmd, "--offline"])
    except subprocess.CalledProcessError:
        run(build_cmd)


def _build_single_sdist(
    uv_bin: str,
    pkg_path: Path,
    sdist_dir: Path,
    *,
    build_constraints_path: Path | None = BUILD_CONSTRAINTS_PATH,
) -> None:
    print(f"Building sdist for {pkg_path.name}...")
    build_cmd = [
        uv_bin,
        "build",
        "--sdist",
        "--no-create-gitignore",
    ]
    if build_constraints_path is not None:
        build_cmd.extend(["--build-constraints", str(build_constraints_path.resolve())])
    build_cmd.extend(
        [
            "--out-dir",
            str(sdist_dir),
            str(pkg_path),
        ]
    )
    try:
        run([*build_cmd, "--offline"])
    except subprocess.CalledProcessError:
        run(build_cmd)


def _resolve_required_prebuilt_dirs(
    require_prebuilt: bool | Sequence[str] | None,
    workspace_packages: Sequence[tuple[Path, str]],
) -> set[str]:
    if require_prebuilt is None or require_prebuilt is False:
        return set()

    all_pkg_dirs = {pkg_path.name for pkg_path, _ in workspace_packages}
    if require_prebuilt is True:
        return all_pkg_dirs

    lookup: dict[str, str] = {}
    for pkg_path, pkg_name in workspace_packages:
        lookup[pkg_path.name] = pkg_path.name
        lookup[pkg_path.name.lower()] = pkg_path.name
        lookup[pkg_name] = pkg_path.name
        lookup[pkg_name.lower()] = pkg_path.name
        lookup[_normalize_wheel_prefix(pkg_name)] = pkg_path.name

    tokens = [tok.strip() for tok in require_prebuilt if tok and tok.strip()]
    if not tokens:
        return all_pkg_dirs

    resolved: set[str] = set()
    for token in tokens:
        matched = lookup.get(token) or lookup.get(token.lower())
        if matched is None:
            raise ConsumptionValidationError(
                f"Unknown workspace package in --require-prebuilt: {token!r}"
            )
        resolved.add(matched)
    return resolved


def prepare_wheels(
    dist_dir: Path,
    wheel_dir: Path | None = None,
    *,
    packages_dir: Path = PACKAGES_DIR,
    manifest_path: Path = MANIFEST_PATH,
    require_prebuilt: bool | Sequence[str] | None = None,
) -> list[str]:
    """Populate *dist_dir* from *wheel_dir* and build only missing workspace wheels.

    Returns the list of workspace package directory names that were built.
    """
    dist_dir.mkdir(parents=True, exist_ok=True)
    workspace_packages = discover_workspace_packages(packages_dir)
    required_dirs = _resolve_required_prebuilt_dirs(require_prebuilt, workspace_packages)
    if required_dirs and (wheel_dir is None or not wheel_dir.is_dir()):
        raise ConsumptionValidationError(
            f"--require-prebuilt requires an existing wheel directory (got {wheel_dir})"
        )

    missing_packages: list[tuple[Path, str]] = []
    for pkg_path, pkg_name in workspace_packages:
        matches = (
            _matching_wheels_for_package(wheel_dir, pkg_name)
            if wheel_dir is not None and wheel_dir.is_dir()
            else []
        )
        if pkg_path.name in required_dirs:
            if not matches:
                raise ConsumptionValidationError(
                    f"Missing required prebuilt wheel for workspace package "
                    f"'{pkg_name}' ({pkg_path.name}) in {wheel_dir}"
                )
            if len(matches) > 1:
                raise ConsumptionValidationError(
                    f"Ambiguous prebuilt wheels for workspace package '{pkg_name}' "
                    f"in {wheel_dir}: {[m.name for m in matches]}"
                )
        prebuilt = max(matches) if matches else None
        if prebuilt is not None:
            print(f"Reusing prebuilt wheel for {pkg_path.name}: {prebuilt.name}")
            shutil.copy2(prebuilt, dist_dir / prebuilt.name)
        else:
            missing_packages.append((pkg_path, pkg_name))

    if not missing_packages:
        print("All workspace wheels found in --wheel-dir; skipping wheel builds.")
        return []

    uv_bin = _resolve_uv()
    internal_packages = (
        tighten_dependencies.get_internal_packages(manifest_path) if manifest_path.exists() else {}
    )

    built_names: list[str] = []
    try:
        if internal_packages:
            for pkg_path, _ in missing_packages:
                tighten_dependencies.tighten_file(pkg_path / "pyproject.toml", internal_packages)

        for pkg_path, _ in missing_packages:
            _build_single_wheel(uv_bin, pkg_path, dist_dir)
            built_names.append(pkg_path.name)
    finally:
        if internal_packages:
            tighten_dependencies.restore_files(internal_packages)
        for pkg_path, _ in missing_packages:
            pyproject_path = pkg_path / "pyproject.toml"
            backup_path = pyproject_path.with_suffix(".toml.bak")
            if backup_path.exists():
                shutil.copy2(backup_path, pyproject_path)
                backup_path.unlink()
                print(f"Restored {pyproject_path} from backup")

    return built_names


def prepare_sdists(
    sdist_dir: Path,
    source_sdist_dir: Path | None = None,
    *,
    packages_dir: Path = PACKAGES_DIR,
    manifest_path: Path = MANIFEST_PATH,
    require_prebuilt: bool | Sequence[str] | None = None,
) -> list[str]:
    """Populate *sdist_dir* from *source_sdist_dir* and build only missing workspace sdists."""
    sdist_dir.mkdir(parents=True, exist_ok=True)
    workspace_packages = discover_workspace_packages(packages_dir)
    required_dirs = _resolve_required_prebuilt_dirs(require_prebuilt, workspace_packages)
    if required_dirs and (source_sdist_dir is None or not source_sdist_dir.is_dir()):
        raise ConsumptionValidationError(
            f"--require-prebuilt requires an existing sdist directory (got {source_sdist_dir})"
        )

    missing_packages: list[tuple[Path, str]] = []
    for pkg_path, pkg_name in workspace_packages:
        matches = (
            _matching_sdists_for_package(source_sdist_dir, pkg_name)
            if source_sdist_dir is not None and source_sdist_dir.is_dir()
            else []
        )
        if pkg_path.name in required_dirs:
            if not matches:
                raise ConsumptionValidationError(
                    f"Missing required prebuilt sdist for workspace package "
                    f"'{pkg_name}' ({pkg_path.name}) in {source_sdist_dir}"
                )
            if len(matches) > 1:
                raise ConsumptionValidationError(
                    f"Ambiguous prebuilt sdists for workspace package '{pkg_name}' "
                    f"in {source_sdist_dir}: {[m.name for m in matches]}"
                )
        prebuilt = max(matches) if matches else None
        if prebuilt is not None:
            print(f"Reusing prebuilt sdist for {pkg_path.name}: {prebuilt.name}")
            shutil.copy2(prebuilt, sdist_dir / prebuilt.name)
        else:
            missing_packages.append((pkg_path, pkg_name))

    if not missing_packages:
        print("All workspace sdists found; skipping sdist builds.")
        return []

    uv_bin = _resolve_uv()
    internal_packages = (
        tighten_dependencies.get_internal_packages(manifest_path) if manifest_path.exists() else {}
    )

    built_names: list[str] = []
    try:
        if internal_packages:
            for pkg_path, _ in missing_packages:
                tighten_dependencies.tighten_file(pkg_path / "pyproject.toml", internal_packages)

        for pkg_path, _ in missing_packages:
            _build_single_sdist(uv_bin, pkg_path, sdist_dir)
            built_names.append(pkg_path.name)
    finally:
        if internal_packages:
            tighten_dependencies.restore_files(internal_packages)
        for pkg_path, _ in missing_packages:
            pyproject_path = pkg_path / "pyproject.toml"
            backup_path = pyproject_path.with_suffix(".toml.bak")
            if backup_path.exists():
                shutil.copy2(backup_path, pyproject_path)
                backup_path.unlink()
                print(f"Restored {pyproject_path} from backup")

    return built_names


def verify_sdists(
    sdist_dir: Path,
    packages_dir: Path = PACKAGES_DIR,
) -> None:
    """Inspect every workspace sdist archive for safe layout, metadata, ``py.typed``, and resources."""
    for pkg_path, pkg_name, import_pkg in discover_workspace_import_packages(packages_dir):
        sdist_path = _find_sdist_for_package(sdist_dir, pkg_name)
        if sdist_path is None:
            raise ConsumptionValidationError(
                f"Missing built sdist for workspace package '{pkg_name}' in {sdist_dir}"
            )

        with tarfile.open(sdist_path, "r:gz") as tf:
            members = tf.getmembers()
            if not members:
                raise ConsumptionValidationError(f"Sdist '{sdist_path.name}' is empty")

            top_dirs: set[str] = set()
            member_by_name: dict[str, tarfile.TarInfo] = {}
            for member in members:
                norm_name = member.name.replace("\\", "/")
                while norm_name.startswith("./"):
                    norm_name = norm_name[2:]
                parts = [p for p in norm_name.split("/") if p]
                if (
                    not parts
                    or member.name.startswith("/")
                    or ".." in parts
                    or member.issym()
                    or member.islnk()
                ):
                    raise ConsumptionValidationError(
                        f"Sdist '{sdist_path.name}' contains unsafe tar member '{member.name}'"
                    )
                top_dirs.add(parts[0])
                member_by_name["/".join(parts)] = member

            if len(top_dirs) != 1:
                raise ConsumptionValidationError(
                    f"Sdist '{sdist_path.name}' must have a single top-level directory, "
                    f"found {sorted(top_dirs)}"
                )
            top_dir = next(iter(top_dirs))

            required_entries = [
                f"{top_dir}/PKG-INFO",
                f"{top_dir}/pyproject.toml",
                f"{top_dir}/README.md",
                f"{top_dir}/src/{import_pkg}/__init__.py",
                f"{top_dir}/src/{import_pkg}/py.typed",
            ]
            for res_rel in _iter_expected_package_resources(pkg_path, import_pkg):
                required_entries.append(f"{top_dir}/src/{import_pkg}/{res_rel}")

            missing_entries = [
                entry for entry in dict.fromkeys(required_entries) if entry not in member_by_name
            ]
            if missing_entries:
                raise ConsumptionValidationError(
                    f"Sdist '{sdist_path.name}' is missing required entries: {missing_entries}"
                )

            pkg_info_file = tf.extractfile(member_by_name[f"{top_dir}/PKG-INFO"])
            pyproject_file = tf.extractfile(member_by_name[f"{top_dir}/pyproject.toml"])
            if pkg_info_file is None or pyproject_file is None:
                raise ConsumptionValidationError(
                    f"Sdist '{sdist_path.name}' metadata files are not regular files"
                )
            pkg_info_msg = email.message_from_bytes(pkg_info_file.read())
            sdist_pyproject = tomllib.loads(pyproject_file.read().decode("utf-8"))

        content_type = (
            (pkg_info_msg.get("Description-Content-Type") or "").split(";")[0].strip().lower()
        )
        if content_type != "text/markdown":
            raise ConsumptionValidationError(
                f"Sdist '{sdist_path.name}' expected Description-Content-Type 'text/markdown', "
                f"got {pkg_info_msg.get('Description-Content-Type')!r}"
            )
        payload = pkg_info_msg.get_payload()
        if not isinstance(payload, str) or not payload.strip():
            raise ConsumptionValidationError(
                f"Sdist '{sdist_path.name}' has an empty PKG-INFO description body"
            )
        license_val = (
            pkg_info_msg.get("License-Expression") or pkg_info_msg.get("License") or ""
        ).strip()
        if license_val != "MIT":
            raise ConsumptionValidationError(
                f"Sdist '{sdist_path.name}' expected MIT license metadata, got {license_val!r}"
            )
        classifiers = set(pkg_info_msg.get_all("Classifier", []))
        if TYPED_CLASSIFIER not in classifiers:
            raise ConsumptionValidationError(
                f"Sdist '{sdist_path.name}' is missing classifier {TYPED_CLASSIFIER!r}"
            )
        missing_classifiers = [c for c in REQUIRED_PYTHON_CLASSIFIERS if c not in classifiers]
        if missing_classifiers:
            raise ConsumptionValidationError(
                f"Sdist '{sdist_path.name}' is missing classifiers: {missing_classifiers}"
            )

        build_system = sdist_pyproject.get("build-system", {})
        if not isinstance(build_system, dict) or not has_pinned_hatchling_bounds(build_system):
            raise ConsumptionValidationError(
                f"Sdist '{sdist_path.name}' pyproject.toml must pin hatchling version bounds "
                f"in [build-system], got {build_system!r}"
            )

        print(f"Verified sdist archive {sdist_path.name} ({top_dir}/src/{import_pkg}/py.typed).")


def verify_sdist_clean_room_rebuilds(
    sdist_dir: Path,
    *,
    packages_dir: Path = PACKAGES_DIR,
    uv_lock_path: Path = UV_LOCK_PATH,
    build_constraints_path: Path | None = BUILD_CONSTRAINTS_PATH,
    consumer_source: str = _CONSUMER_TYPING_CHECK,
) -> None:
    """Rebuild wheels from sdists in a clean-room temp directory and validate typed installs."""
    uv_bin = _resolve_uv()
    discovered = discover_workspace_import_packages(packages_dir)
    print("\n>>> Validating Clean-Room Sdist Rebuilds")

    with tempfile.TemporaryDirectory(prefix="imednet-sdist-cleanroom-") as tmpdir:
        tmp_root = Path(tmpdir)
        clean_sdists = tmp_root / "sdists"
        rebuilt_wheels = tmp_root / "rebuilt-wheels"
        clean_sdists.mkdir(parents=True)
        rebuilt_wheels.mkdir(parents=True)

        clean_env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "MYPYPATH"}}

        for _, pkg_name, _ in discovered:
            sdist_path = _find_sdist_for_package(sdist_dir, pkg_name)
            if sdist_path is None:
                raise ConsumptionValidationError(
                    f"Missing sdist for clean-room rebuild of '{pkg_name}' in {sdist_dir}"
                )
            sdist_copy = clean_sdists / sdist_path.name
            shutil.copy2(sdist_path, sdist_copy)
            build_cmd = [
                uv_bin,
                "build",
                "--wheel",
                "--no-config",
                "--no-create-gitignore",
            ]
            if build_constraints_path is not None:
                build_cmd.extend(["--build-constraints", str(build_constraints_path.resolve())])
            build_cmd.extend(
                [
                    "--out-dir",
                    str(rebuilt_wheels),
                    str(sdist_copy),
                ]
            )
            try:
                run([*build_cmd, "--offline"], cwd=tmpdir, env=clean_env)
            except subprocess.CalledProcessError:
                try:
                    run(build_cmd, cwd=tmpdir, env=clean_env)
                except subprocess.CalledProcessError as e:
                    output = (e.stdout or "") + (e.stderr or "")
                    raise ConsumptionValidationError(
                        f"Clean-room wheel rebuild failed for sdist '{sdist_path.name}':\n{output}"
                    ) from e

        try:
            verify_wheel_metadata(rebuilt_wheels, packages_dir=packages_dir)
        except ValueError as e:
            raise ConsumptionValidationError(
                f"Rebuilt wheel metadata validation failed: {e}"
            ) from e
        verify_wheel_py_typed(rebuilt_wheels, packages_dir=packages_dir)
        verify_wheel_mypy_strict(
            rebuilt_wheels,
            packages_dir=packages_dir,
            uv_lock_path=uv_lock_path,
            consumer_source=consumer_source,
        )


def _write_locked_registry_constraints(
    target_file: Path,
    workspace_pkg_names: set[str],
    uv_lock_path: Path = UV_LOCK_PATH,
) -> Path | None:
    """Write third-party version pins from ``uv.lock`` so ``uv`` resolves cached wheels."""
    if not uv_lock_path.is_file():
        return None

    lock_data = tomllib.loads(uv_lock_path.read_text(encoding="utf-8"))
    packages = lock_data.get("package", [])
    name_counts = Counter(pkg.get("name", "") for pkg in packages if pkg.get("name"))
    normalized_workspace = {_normalize_wheel_prefix(name) for name in workspace_pkg_names}

    lines: list[str] = []
    for pkg in packages:
        name = pkg.get("name")
        version = pkg.get("version")
        source = pkg.get("source", {})
        if (
            not name
            or not version
            or name_counts[name] != 1
            or "registry" not in source
            or _normalize_wheel_prefix(name) in normalized_workspace
        ):
            continue
        lines.append(f"{name}=={version}")

    if not lines:
        return None

    target_file.write_text("\n".join(sorted(lines)) + "\n", encoding="utf-8")
    return target_file


def _resolve_workspace_wheels(
    dist_dir: Path,
    packages_dir: Path = PACKAGES_DIR,
) -> dict[str, Path]:
    workspace_wheels: dict[str, Path] = {}
    for _, pkg_name in discover_workspace_packages(packages_dir):
        matched = _find_wheel_for_package(dist_dir, pkg_name)
        if matched is not None:
            workspace_wheels[pkg_name] = matched
    return workspace_wheels


def _install_into_venv(
    uv_bin: str,
    python_bin: Path,
    dist_dir: Path,
    constraints_file: Path,
    locked_constraints_file: Path | None,
    install_specs: Sequence[str],
    tmpdir: str,
    *,
    allow_unlocked_fallback: bool = False,
) -> None:
    base_cmd = [
        uv_bin,
        "pip",
        "install",
        "--python",
        str(python_bin),
        "--find-links",
        str(dist_dir),
        "-c",
        str(constraints_file),
    ]
    if locked_constraints_file is not None:
        locked_cmd = [*base_cmd, "-c", str(locked_constraints_file), *install_specs]
        try:
            run([*locked_cmd, "--offline"], cwd=tmpdir)
            return
        except subprocess.CalledProcessError:
            try:
                run(locked_cmd, cwd=tmpdir)
                return
            except subprocess.CalledProcessError:
                if not allow_unlocked_fallback:
                    raise

    unlocked_cmd = [*base_cmd, *install_specs]
    try:
        run([*unlocked_cmd, "--offline"], cwd=tmpdir)
    except subprocess.CalledProcessError:
        run(unlocked_cmd, cwd=tmpdir)


def _resolve_host_mypy() -> Path | None:
    exe_name = "mypy.exe" if os.name == "nt" else "mypy"
    sibling = Path(sys.executable).with_name(exe_name)
    if sibling.is_file():
        return sibling
    which_mypy = shutil.which("mypy")
    return Path(which_mypy) if which_mypy is not None else None


def verify_wheel_mypy_strict(
    dist_dir: Path,
    *,
    packages_dir: Path = PACKAGES_DIR,
    uv_lock_path: Path = UV_LOCK_PATH,
    consumer_source: str = _CONSUMER_TYPING_CHECK,
) -> None:
    """Install all workspace wheels into an isolated venv and run ``mypy --strict``."""
    uv_bin = _resolve_uv()
    discovered = discover_workspace_import_packages(packages_dir)
    print("\n>>> Validating PEP 561 Consumer Typing (mypy --strict)")

    with tempfile.TemporaryDirectory() as tmpdir:
        venv_dir = Path(tmpdir) / "venv"
        run([uv_bin, "venv", "--python", sys.executable, str(venv_dir)], cwd=tmpdir)

        if os.name == "nt":
            python_bin = venv_dir / "Scripts" / "python.exe"
            venv_mypy = venv_dir / "Scripts" / "mypy.exe"
        else:
            python_bin = venv_dir / "bin" / "python"
            venv_mypy = venv_dir / "bin" / "mypy"

        workspace_wheels = _resolve_workspace_wheels(dist_dir, packages_dir)
        missing_wheels = [
            pkg_name for _, pkg_name, _ in discovered if pkg_name not in workspace_wheels
        ]
        if missing_wheels:
            raise ConsumptionValidationError(
                f"Missing built wheels for mypy strict validation: {missing_wheels}"
            )

        constraints_file = Path(tmpdir) / "workspace-constraints.txt"
        constraints_file.write_text(
            "\n".join(
                f"{pkg_name} @ {wheel_path.resolve().as_uri()}"
                for pkg_name, wheel_path in sorted(workspace_wheels.items())
            )
            + "\n",
            encoding="utf-8",
        )
        locked_constraints_file = _write_locked_registry_constraints(
            Path(tmpdir) / "locked-constraints.txt",
            set(workspace_wheels.keys()),
            uv_lock_path=uv_lock_path,
        )

        install_specs = [
            f"{pkg_name} @ {wheel_path.resolve().as_uri()}"
            for pkg_name, wheel_path in sorted(workspace_wheels.items())
        ]
        mypy_bin = _resolve_host_mypy()
        if mypy_bin is None:
            install_specs.append("mypy")
            mypy_bin = venv_mypy

        _install_into_venv(
            uv_bin,
            python_bin,
            dist_dir,
            constraints_file,
            locked_constraints_file,
            install_specs,
            tmpdir,
        )

        clean_env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "MYPYPATH"}}

        import_names = [import_pkg for _, _, import_pkg in discovered]
        origin_probe = (
            "import importlib, pathlib; "
            f"venv_root = pathlib.Path({str(venv_dir)!r}).resolve(); "
            f"pkgs = {import_names!r}; "
            "mods = [importlib.import_module(p) for p in pkgs]; "
            "bad = [m.__name__ for m in mods if not pathlib.Path(m.__file__).resolve().is_relative_to(venv_root)]; "
            "assert not bad, f'Packages did not resolve from installed wheels: {bad}'; "
            "missing_typed = [m.__name__ for m in mods if not (pathlib.Path(m.__file__).parent / 'py.typed').is_file()]; "
            "assert not missing_typed, f'Installed wheels missing py.typed on disk: {missing_typed}'"
        )
        run([str(python_bin), "-c", origin_probe], cwd=tmpdir, env=clean_env)

        consumer_file = Path(tmpdir) / "consumer_typing.py"
        consumer_file.write_text(consumer_source, encoding="utf-8")

        try:
            res = run(
                [
                    str(mypy_bin),
                    "--strict",
                    "--python-executable",
                    str(python_bin),
                    str(consumer_file),
                ],
                cwd=tmpdir,
                env=clean_env,
            )
        except subprocess.CalledProcessError as e:
            output = (e.stdout or "") + (e.stderr or "")
            raise ConsumptionValidationError(
                f"mypy --strict failed against installed workspace wheels:\n{output}"
            ) from e

        print(res.stdout.strip())


def validate_scenario(
    name: str,
    install_items: Sequence[str],
    smoke_checks: Sequence[dict[str, Any]],
    dist_dir: Path,
    *,
    packages_dir: Path = PACKAGES_DIR,
    uv_lock_path: Path = UV_LOCK_PATH,
) -> None:
    """Validate a single clean-venv package consumption scenario."""
    uv_bin = _resolve_uv()
    print(f"\n>>> Validating Scenario: {name}")
    with tempfile.TemporaryDirectory() as tmpdir:
        venv_dir = Path(tmpdir) / "venv"
        print(f"Creating venv at {venv_dir}")
        run([uv_bin, "venv", "--python", sys.executable, str(venv_dir)], cwd=tmpdir)

        if os.name == "nt":
            python_bin = venv_dir / "Scripts" / "python.exe"
            imednet_bin = venv_dir / "Scripts" / "imednet.exe"
        else:
            python_bin = venv_dir / "bin" / "python"
            imednet_bin = venv_dir / "bin" / "imednet"

        workspace_wheels = _resolve_workspace_wheels(dist_dir, packages_dir)
        constraints_file = Path(tmpdir) / "workspace-constraints.txt"
        constraints_file.write_text(
            "\n".join(
                f"{pkg_name} @ {wheel_path.resolve().as_uri()}"
                for pkg_name, wheel_path in sorted(workspace_wheels.items())
            )
            + "\n",
            encoding="utf-8",
        )
        locked_constraints_file = _write_locked_registry_constraints(
            Path(tmpdir) / "locked-constraints.txt",
            set(workspace_wheels.keys()),
            uv_lock_path=uv_lock_path,
        )

        install_specs: list[str] = []
        for item in install_items:
            base_pkg = item.split("[")[0]
            extra = item[len(base_pkg) :] if "[" in item else ""
            wheel_path = workspace_wheels.get(base_pkg)
            if wheel_path is not None:
                install_specs.append(f"{base_pkg}{extra} @ {wheel_path.resolve().as_uri()}")
            else:
                install_specs.append(item)

        print(f"Installing packages: {list(install_items)}")
        try:
            _install_into_venv(
                uv_bin,
                python_bin,
                dist_dir,
                constraints_file,
                locked_constraints_file,
                install_specs,
                tmpdir,
            )
        except subprocess.CalledProcessError as e:
            print(f"Installation failed: {e.stdout}\n{e.stderr}")
            raise

        for check in smoke_checks:
            script = check.get("script")
            cmd = check.get("cmd", script or "")
            expect_fail = check.get("expect_fail", False)
            contains = check.get("contains")
            not_contains = check.get("not_contains")
            expect_empty_stderr = check.get("expect_empty_stderr", False)
            extra_env = check.get("env")
            run_kwargs: dict[str, Any] = {}
            if extra_env is not None:
                clean_env = {k: v for k, v in os.environ.items() if not k.startswith("IMEDNET_")}
                clean_env.update(extra_env)
                run_kwargs["env"] = clean_env

            try:
                if script:
                    script_path = (ROOT / script).resolve()
                    print(f"Running script: {script} (expect_fail={expect_fail})")
                    res = run([str(python_bin), str(script_path)], **run_kwargs)
                elif cmd.startswith("import "):
                    print(f"Checking import: {cmd} (expect_fail={expect_fail})")
                    res = run([str(python_bin), "-c", cmd], **run_kwargs)
                elif cmd.startswith("imednet "):
                    print(f"Checking command: {cmd} (expect_fail={expect_fail})")
                    full_cmd = [str(imednet_bin), *cmd.split()[1:]]
                    res = run(full_cmd, **run_kwargs)
                else:
                    print(f"Running custom command: {cmd} (expect_fail={expect_fail})")
                    res = run([str(python_bin), "-c", cmd], **run_kwargs)

                output = res.stdout + res.stderr
                if expect_fail:
                    print(f"Command '{cmd}' succeeded but was expected to fail.")
                    print(output)
                    raise ConsumptionValidationError(
                        f"Command '{cmd}' succeeded in scenario '{name}' but was expected to fail."
                    )

                if expect_empty_stderr and res.stderr.strip():
                    print(f"Command '{cmd}' emitted unexpected stderr:\n{res.stderr}")
                    raise ConsumptionValidationError(
                        f"Command '{cmd}' in scenario '{name}' emitted non-empty stderr."
                    )

                if contains and contains not in output:
                    print(f"Output of '{cmd}' did not contain expected string: {contains}")
                    print(f"Output: {output}")
                    raise ConsumptionValidationError(
                        f"Output of '{cmd}' in scenario '{name}' did not contain '{contains}'."
                    )

                if not_contains and not_contains in output:
                    print(f"Output of '{cmd}' contained unexpected string: {not_contains}")
                    print(f"Output: {output}")
                    raise ConsumptionValidationError(
                        f"Output of '{cmd}' in scenario '{name}' contained '{not_contains}'."
                    )

            except subprocess.CalledProcessError as e:
                output = e.stdout + e.stderr
                if not expect_fail:
                    print(f"Command '{cmd}' failed unexpectedly:")
                    print(output)
                    raise
                print(f"Command '{cmd}' failed as expected.")
                if contains and contains not in output:
                    print(f"Error output of '{cmd}' did not contain expected string: {contains}")
                    print(f"Output: {output}")
                    raise ConsumptionValidationError(
                        f"Error output of '{cmd}' in scenario '{name}' "
                        f"did not contain '{contains}'."
                    ) from e


_AIRFLOW_PROVIDER_ENTRY_POINT_CHECK = (
    "import importlib.metadata as m; "
    "eps = [ep for ep in m.entry_points(group='apache_airflow_provider') "
    "if ep.value == 'apache_airflow_providers_imednet:get_provider_info']; "
    "assert len(eps) == 1 and eps[0].load()()['package-name'] == 'apache-airflow-providers-imednet'"
)


def _extra_requires_check(dist_name: str, extra_name: str, expected_pkgs: Sequence[str]) -> str:
    expected_repr = repr(sorted(_normalize_wheel_prefix(p) for p in expected_pkgs))
    marker_expr = f"extra == '{extra_name}'"
    return (
        "import importlib.metadata as m, re; "
        f"reqs = m.requires({dist_name!r}) or []; "
        f"marker = {marker_expr!r}; "
        "active = {re.sub(r'[-_.]+', '_', r.split(';')[0].strip().split()[0].split('[')[0]"
        ".split('>')[0].split('<')[0].split('=')[0].split('!')[0].split('~')[0]).lower() "
        "for r in reqs if ';' in r and marker in r.split(';', 1)[1].replace('\"', \"'\")}; "
        f"expected = set({expected_repr}); "
        "assert expected <= active, f'Missing extra metadata {expected - active} in {active}'"
    )


def build_scenarios() -> list[dict[str, Any]]:
    """Build isolated validation scenarios covering base packages and all declared extras."""
    return [
        # ------------------------------------------------------------------
        # Base workspace package scenarios
        # ------------------------------------------------------------------
        {
            "name": "core-minimal",
            "install": ["imednet"],
            "smoke": [
                {"cmd": "import imednet"},
                {"cmd": "import jsonschema"},
                {"cmd": "import snowflake.connector", "expect_fail": True},
                {"cmd": "import imednet_workflows", "expect_fail": True},
                {"cmd": "import imednet_sinks", "expect_fail": True},
                {"cmd": "import imednet_tui", "expect_fail": True},
                {
                    "cmd": (
                        "from imednet.models.subjects import Subject; "
                        "assert 'subject_id' in Subject.model_fields "
                        "and 'subject_key' in Subject.model_fields"
                    ),
                },
                {
                    "cmd": (
                        "from imednet.models.records import Record; "
                        "assert 'record_id' in Record.model_fields"
                    ),
                },
                {
                    "cmd": "imednet --help",
                    "expect_fail": False,
                    "contains": "pip install 'imednet[cli]'",
                },
                {
                    "cmd": "python examples/quick_start.py",
                    "script": "examples/quick_start.py",
                    "env": {"IMEDNET_SIMULATION_MODE": "true"},
                    "expect_empty_stderr": True,
                },
                {
                    "cmd": "python examples/async_quick_start.py",
                    "script": "examples/async_quick_start.py",
                    "env": {"IMEDNET_SIMULATION_MODE": "true"},
                    "expect_empty_stderr": True,
                },
            ],
        },
        {
            "name": "workflows-isolated",
            "install": ["imednet-workflows"],
            "smoke": [
                {"cmd": "import imednet_workflows"},
                {"cmd": "import imednet"},
                {
                    "cmd": (
                        "from imednet.sdk import ImednetSDK; "
                        "sdk = ImednetSDK(api_key='k', security_key='s', simulation_mode=True); "
                        "assert sdk.workflows.data_extraction is not None"
                    ),
                },
                {"cmd": "imednet workflows extract-records --help", "contains": "usage:"},
                {"cmd": "import imednet_sinks", "expect_fail": True},
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        {
            "name": "sinks-minimal",
            "install": ["imednet-plugins-sinks"],
            "smoke": [
                {"cmd": "import imednet_sinks"},
                {
                    "cmd": (
                        "import importlib.metadata as m; "
                        "eps = {ep.name: ep.load() for ep in m.entry_points(group='imednet.plugins')}; "
                        "assert callable(eps['sinks'])"
                    ),
                },
                {"cmd": "import pymongo", "expect_fail": True},
                {"cmd": "import neo4j", "expect_fail": True},
                {"cmd": "import snowflake.connector", "expect_fail": True},
                {"cmd": "import imednet_workflows", "expect_fail": True},
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        {
            "name": "airflow-provider",
            "install": ["apache-airflow-providers-imednet"],
            "smoke": [
                {
                    "cmd": (
                        "import apache_airflow_providers_imednet; "
                        "from apache_airflow_providers_imednet.hooks import ImednetHook; "
                        "from apache_airflow_providers_imednet.operators.export import ImednetExportOperator; "
                        f"{_AIRFLOW_PROVIDER_ENTRY_POINT_CHECK}"
                    ),
                },
                {"cmd": "import imednet_sinks", "expect_fail": True},
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        # ------------------------------------------------------------------
        # imednet optional dependency groups (9 of 9)
        # ------------------------------------------------------------------
        {
            "name": "core-cli",
            "install": ["imednet[cli]"],
            "smoke": [
                {"cmd": "import dotenv"},
                {"cmd": "import pythonjsonlogger"},
                {"cmd": "import pygments"},
                {
                    "cmd": (
                        "from imednet.utils.json_logging import configure_json_logging; "
                        "configure_json_logging()"
                    ),
                    "not_contains": "python-json-logger not installed",
                },
                {"cmd": "imednet --help", "contains": "workflows"},
                {
                    "cmd": "imednet workflows extract-records",
                    "expect_fail": True,
                    "contains": "The workflows plugin is not installed.",
                },
                {"cmd": "import imednet_workflows", "expect_fail": True},
                {"cmd": "import imednet_sinks", "expect_fail": True},
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        {
            "name": "core-crypto",
            "install": ["imednet[crypto]"],
            "smoke": [
                {"cmd": "import cryptography.fernet"},
                {
                    "cmd": (
                        "import tempfile; from pathlib import Path; "
                        "from cryptography.fernet import Fernet; "
                        "from imednet.auth.credentials import Credentials; "
                        "from imednet.auth.stores import EncryptedFileCredentialStore; "
                        "d = tempfile.TemporaryDirectory(); "
                        "s = EncryptedFileCredentialStore(path=Path(d.name) / 'vault.enc', key=Fernet.generate_key().decode()); "
                        "s.set_credentials(Credentials(api_key='k', security_key='s')); "
                        "c = s.get_credentials(); assert c is not None and c.api_key == 'k'; "
                        "s.clear(); assert s.get_credentials() is None; d.cleanup()"
                    ),
                },
                {"cmd": "import imednet_workflows", "expect_fail": True},
                {"cmd": "import imednet_sinks", "expect_fail": True},
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        {
            "name": "core-duckdb",
            "install": ["imednet[duckdb]"],
            "smoke": [
                {"cmd": "import duckdb"},
                {
                    "cmd": (
                        "from imednet.cli import export_to_duckdb; "
                        "assert callable(export_to_duckdb)"
                    ),
                },
                {"cmd": "imednet export duckdb --help", "contains": "usage:"},
                {"cmd": "import imednet_workflows", "expect_fail": True},
                {"cmd": "import imednet_sinks", "expect_fail": True},
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        {
            "name": "core-export",
            "install": ["imednet[export]"],
            "smoke": [
                {"cmd": "import pandas, sqlalchemy, pyarrow, openpyxl, duckdb, imednet_workflows"},
                {
                    "cmd": (
                        "from imednet.sdk import ImednetSDK; "
                        "sdk = ImednetSDK(api_key='k', security_key='s', simulation_mode=True); "
                        "assert sdk.workflows.data_extraction is not None"
                    ),
                },
                {"cmd": "imednet export csv --help", "contains": "usage:"},
                {"cmd": "import imednet_sinks", "expect_fail": True},
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        {
            "name": "core-keyring",
            "install": ["imednet[keyring]"],
            "smoke": [
                {"cmd": "import keyring"},
                {
                    "cmd": (
                        "from imednet.auth.credentials import Credentials\n"
                        "from imednet.auth.stores import KeyringCredentialStore\n"
                        "class _MemKR:\n"
                        "    priority = 1\n"
                        "    def __init__(self): self._d = {}\n"
                        "    def get_password(self, s, u): return self._d.get((s, u))\n"
                        "    def set_password(self, s, u, p): self._d[(s, u)] = p\n"
                        "    def delete_password(self, s, u): self._d.pop((s, u), None)\n"
                        "s = KeyringCredentialStore(backend=_MemKR())\n"
                        "s.set_credentials(Credentials(api_key='k', security_key='s'))\n"
                        "c = s.get_credentials(); assert c is not None and c.api_key == 'k'\n"
                        "s.clear(); assert s.get_credentials() is None"
                    ),
                },
                {"cmd": "import imednet_workflows", "expect_fail": True},
                {"cmd": "import imednet_sinks", "expect_fail": True},
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        {
            "name": "core-mongodb",
            "install": ["imednet[mongodb]"],
            "smoke": [
                {"cmd": "import pymongo"},
                {"cmd": "import imednet_sinks.document"},
                {
                    "cmd": (
                        "from imednet.spi.sink_base import _require_optional_dep; "
                        "from imednet.sdk import ImednetSDK; "
                        "assert _require_optional_dep('pymongo', 'mongodb') is not None; "
                        "sdk = ImednetSDK(api_key='k', security_key='s', simulation_mode=True); "
                        "assert sdk.sinks.MongoDbExportSink is not None"
                    ),
                },
                {"cmd": "import imednet_workflows", "expect_fail": True},
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        {
            "name": "core-neo4j",
            "install": ["imednet[neo4j]"],
            "smoke": [
                {"cmd": "import neo4j"},
                {"cmd": "import imednet_sinks.graph"},
                {
                    "cmd": (
                        "from imednet.spi.sink_base import _require_optional_dep; "
                        "from imednet.sdk import ImednetSDK; "
                        "assert _require_optional_dep('neo4j', 'neo4j') is not None; "
                        "sdk = ImednetSDK(api_key='k', security_key='s', simulation_mode=True); "
                        "assert sdk.sinks.Neo4jExportSink is not None"
                    ),
                },
                {"cmd": "import imednet_workflows", "expect_fail": True},
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        {
            "name": "core-snowflake",
            "install": ["imednet[snowflake]"],
            "smoke": [
                {"cmd": "import snowflake.connector"},
                {"cmd": "import pyarrow"},
                {"cmd": "import imednet_sinks.warehouse"},
                {
                    "cmd": (
                        "import pyarrow; "
                        "from imednet.spi.sink_base import _require_optional_dep; "
                        "from imednet.sdk import ImednetSDK; "
                        "assert pyarrow.__version__ and "
                        "_require_optional_dep('snowflake.connector', 'snowflake').__version__; "
                        "sdk = ImednetSDK(api_key='k', security_key='s', simulation_mode=True); "
                        "assert sdk.sinks.SnowflakeExportSink is not None"
                    ),
                },
                {"cmd": "import imednet_workflows", "expect_fail": True},
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        {
            "name": "core-tui",
            "install": ["imednet[tui]"],
            "smoke": [
                {"cmd": "import imednet_tui"},
                {"cmd": "import textual"},
                {
                    "cmd": (
                        "import importlib.metadata as m; "
                        "eps = {ep.name: ep.load() for ep in m.entry_points(group='imednet.cli_plugins')}; "
                        "assert callable(eps['tui'])"
                    ),
                },
                {
                    "cmd": "imednet tui --help",
                    "contains": "usage:",
                    "not_contains": "not installed",
                },
                {"cmd": "import imednet_workflows", "expect_fail": True},
                {"cmd": "import imednet_sinks", "expect_fail": True},
            ],
        },
        # ------------------------------------------------------------------
        # imednet-plugins-sinks optional dependency groups (4 of 4)
        # ------------------------------------------------------------------
        {
            "name": "sinks-neo4j",
            "install": ["imednet-plugins-sinks[neo4j]"],
            "smoke": [
                {"cmd": "import neo4j"},
                {"cmd": "import imednet_sinks.graph"},
                {
                    "cmd": (
                        "import importlib.metadata as m; "
                        "from imednet.spi.sink_base import _require_optional_dep; "
                        "assert _require_optional_dep('neo4j', 'neo4j') is not None; "
                        "sinks = {ep.name: ep.load() for ep in m.entry_points(group='imednet.sinks')}; "
                        "cfgs = {ep.name: ep.load() for ep in m.entry_points(group='imednet.sink_configs')}; "
                        "assert sinks['neo4j'] is not None and cfgs['neo4j'] is not None"
                    ),
                },
                {"cmd": "import pymongo", "expect_fail": True},
                {"cmd": "import snowflake.connector", "expect_fail": True},
                {"cmd": "import imednet_workflows", "expect_fail": True},
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        {
            "name": "sinks-mongodb",
            "install": ["imednet-plugins-sinks[mongodb]"],
            "smoke": [
                {"cmd": "import pymongo"},
                {"cmd": "import imednet_sinks.document"},
                {
                    "cmd": (
                        "import importlib.metadata as m; "
                        "from imednet.spi.sink_base import _require_optional_dep; "
                        "assert _require_optional_dep('pymongo', 'mongodb') is not None; "
                        "sinks = {ep.name: ep.load() for ep in m.entry_points(group='imednet.sinks')}; "
                        "cfgs = {ep.name: ep.load() for ep in m.entry_points(group='imednet.sink_configs')}; "
                        "assert sinks['mongodb'] is not None and cfgs['mongodb'] is not None"
                    ),
                },
                {"cmd": "import neo4j", "expect_fail": True},
                {"cmd": "import snowflake.connector", "expect_fail": True},
                {"cmd": "import imednet_workflows", "expect_fail": True},
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        {
            "name": "sinks-snowflake",
            "install": ["imednet-plugins-sinks[snowflake]"],
            "smoke": [
                {"cmd": "import snowflake.connector"},
                {"cmd": "import pyarrow"},
                {"cmd": "import imednet_sinks.warehouse"},
                {
                    "cmd": (
                        "import importlib.metadata as m; "
                        "from imednet.spi.sink_base import _require_optional_dep; "
                        "assert _require_optional_dep('snowflake.connector', 'snowflake').__version__; "
                        "sinks = {ep.name: ep.load() for ep in m.entry_points(group='imednet.sinks')}; "
                        "cfgs = {ep.name: ep.load() for ep in m.entry_points(group='imednet.sink_configs')}; "
                        "assert sinks['snowflake'] is not None and cfgs['snowflake'] is not None"
                    ),
                },
                {"cmd": "import pymongo", "expect_fail": True},
                {"cmd": "import neo4j", "expect_fail": True},
                {"cmd": "import imednet_workflows", "expect_fail": True},
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        {
            "name": "sinks-all",
            "install": ["imednet-plugins-sinks[all]"],
            "smoke": [
                {"cmd": "import snowflake.connector"},
                {"cmd": "import pyarrow"},
                {"cmd": "import pymongo"},
                {"cmd": "import neo4j"},
                {
                    "cmd": (
                        "from imednet.sdk import ImednetSDK; "
                        "sdk = ImednetSDK(api_key='k', security_key='s', simulation_mode=True); "
                        "assert sdk.sinks.MongoDbExportSink and sdk.sinks.Neo4jExportSink "
                        "and sdk.sinks.SnowflakeExportSink"
                    ),
                },
                {"cmd": "import imednet_workflows", "expect_fail": True},
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        # ------------------------------------------------------------------
        # apache-airflow-providers-imednet optional dependency groups (10 of 10)
        # ------------------------------------------------------------------
        {
            "name": "airflow-amazon",
            "install": ["apache-airflow-providers-imednet[amazon]"],
            "smoke": [
                {
                    "cmd": (
                        "import airflow.providers.amazon; "
                        "from airflow.providers.amazon.aws.hooks.s3 import S3Hook; "
                        "assert S3Hook is not None; "
                        f"{_AIRFLOW_PROVIDER_ENTRY_POINT_CHECK}"
                    ),
                },
                {"cmd": "import imednet_sinks", "expect_fail": True},
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        {
            "name": "airflow-duckdb",
            "install": ["apache-airflow-providers-imednet[duckdb]"],
            "smoke": [
                {
                    "cmd": (
                        "import duckdb; "
                        "from apache_airflow_providers_imednet.export import export_to_duckdb; "
                        "assert callable(export_to_duckdb); "
                        f"{_AIRFLOW_PROVIDER_ENTRY_POINT_CHECK}"
                    ),
                },
                {"cmd": "import imednet_sinks", "expect_fail": True},
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        {
            "name": "airflow-export",
            "install": ["apache-airflow-providers-imednet[export]"],
            "smoke": [
                {
                    "cmd": (
                        "import pandas, sqlalchemy, pyarrow, openpyxl, duckdb, imednet_workflows; "
                        "from apache_airflow_providers_imednet.operators.export import ImednetExportOperator; "
                        "assert ImednetExportOperator is not None; "
                        f"{_extra_requires_check('apache-airflow-providers-imednet', 'export', ['pandas', 'sqlalchemy', 'pyarrow', 'openpyxl', 'duckdb', 'imednet-workflows'])}; "
                        f"{_AIRFLOW_PROVIDER_ENTRY_POINT_CHECK}"
                    ),
                },
                {"cmd": "import imednet_sinks", "expect_fail": True},
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        {
            "name": "airflow-mongodb",
            "install": ["apache-airflow-providers-imednet[mongodb]"],
            "smoke": [
                {
                    "cmd": (
                        "import pymongo, imednet_sinks.document; "
                        "from imednet.sdk import ImednetSDK; "
                        "sdk = ImednetSDK(api_key='k', security_key='s', simulation_mode=True); "
                        "assert sdk.sinks.MongoDbExportSink is not None; "
                        f"{_AIRFLOW_PROVIDER_ENTRY_POINT_CHECK}"
                    ),
                },
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        {
            "name": "airflow-neo4j",
            "install": ["apache-airflow-providers-imednet[neo4j]"],
            "smoke": [
                {
                    "cmd": (
                        "import neo4j, imednet_sinks.graph; "
                        "from imednet.sdk import ImednetSDK; "
                        "sdk = ImednetSDK(api_key='k', security_key='s', simulation_mode=True); "
                        "assert sdk.sinks.Neo4jExportSink is not None; "
                        f"{_AIRFLOW_PROVIDER_ENTRY_POINT_CHECK}"
                    ),
                },
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        {
            "name": "airflow-openlineage",
            "install": ["apache-airflow-providers-imednet[openlineage]"],
            "smoke": [
                {
                    "cmd": (
                        "import airflow.providers.openlineage; "
                        "from apache_airflow_providers_imednet.operators.export import _load_openlineage_types; "
                        "assert _load_openlineage_types() is not None; "
                        f"{_AIRFLOW_PROVIDER_ENTRY_POINT_CHECK}"
                    ),
                },
                {"cmd": "import imednet_sinks", "expect_fail": True},
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        {
            "name": "airflow-sinks",
            "install": ["apache-airflow-providers-imednet[sinks]"],
            "smoke": [
                {
                    "cmd": (
                        "import imednet_sinks; "
                        "from imednet.sdk import ImednetSDK; "
                        "sdk = ImednetSDK(api_key='k', security_key='s', simulation_mode=True); "
                        "assert sdk.sinks.MongoDbExportSink and sdk.sinks.Neo4jExportSink "
                        "and sdk.sinks.SnowflakeExportSink; "
                        f"{_AIRFLOW_PROVIDER_ENTRY_POINT_CHECK}"
                    ),
                },
                {"cmd": "import pymongo", "expect_fail": True},
                {"cmd": "import neo4j", "expect_fail": True},
                {"cmd": "import snowflake.connector", "expect_fail": True},
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        {
            "name": "airflow-snowflake",
            "install": ["apache-airflow-providers-imednet[snowflake]"],
            "smoke": [
                {
                    "cmd": (
                        "import snowflake.connector, pyarrow, imednet_sinks.warehouse; "
                        "from imednet.sdk import ImednetSDK; "
                        "sdk = ImednetSDK(api_key='k', security_key='s', simulation_mode=True); "
                        "assert sdk.sinks.SnowflakeExportSink is not None; "
                        f"{_AIRFLOW_PROVIDER_ENTRY_POINT_CHECK}"
                    ),
                },
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        {
            "name": "airflow-workflows",
            "install": ["apache-airflow-providers-imednet[workflows]"],
            "smoke": [
                {
                    "cmd": (
                        "import imednet_workflows; "
                        "from imednet.sdk import ImednetSDK; "
                        "sdk = ImednetSDK(api_key='k', security_key='s', simulation_mode=True); "
                        "assert sdk.workflows.data_extraction is not None; "
                        f"{_extra_requires_check('apache-airflow-providers-imednet', 'workflows', ['imednet-workflows'])}; "
                        f"{_AIRFLOW_PROVIDER_ENTRY_POINT_CHECK}"
                    ),
                },
                {"cmd": "import imednet_sinks", "expect_fail": True},
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
        {
            "name": "airflow-all",
            "install": ["apache-airflow-providers-imednet[all]"],
            "smoke": [
                {
                    "cmd": (
                        "import airflow.providers.amazon, airflow.providers.openlineage, "
                        "duckdb, imednet_sinks, imednet_workflows, neo4j, openpyxl, pandas, "
                        "pyarrow, pymongo, snowflake.connector, sqlalchemy; "
                        "from apache_airflow_providers_imednet.operators.export import _load_openlineage_types; "
                        "from imednet.sdk import ImednetSDK; "
                        "assert _load_openlineage_types() is not None; "
                        "sdk = ImednetSDK(api_key='k', security_key='s', simulation_mode=True); "
                        "assert sdk.sinks.SnowflakeExportSink and sdk.workflows.data_extraction; "
                        f"{_extra_requires_check('apache-airflow-providers-imednet', 'all', ['apache-airflow-providers-amazon', 'apache-airflow-providers-openlineage', 'duckdb', 'imednet-plugins-sinks', 'imednet-workflows', 'neo4j', 'openpyxl', 'pandas', 'pyarrow', 'pymongo', 'snowflake-connector-python', 'sqlalchemy'])}; "
                        f"{_AIRFLOW_PROVIDER_ENTRY_POINT_CHECK}"
                    ),
                },
                {"cmd": "import imednet_tui", "expect_fail": True},
            ],
        },
    ]


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Validate clean-environment package and extras consumption."
    )
    parser.add_argument(
        "--wheel-dir",
        type=Path,
        default=None,
        help="Optional directory containing prebuilt workspace wheels (and sdists) to reuse.",
    )
    parser.add_argument(
        "--sdist-dir",
        type=Path,
        default=None,
        help="Optional directory containing prebuilt workspace sdists (defaults to --wheel-dir).",
    )
    parser.add_argument(
        "--require-prebuilt",
        nargs="*",
        default=None,
        metavar="PACKAGE",
        help=(
            "Require prebuilt wheels and sdists instead of rebuilding from source. "
            "Pass zero arguments to require all workspace packages, or pass specific package names."
        ),
    )
    parser.add_argument(
        "--verify-release",
        action="store_true",
        help="Run preflight release wheel bounds, SPI lower-bound, and tag compatibility checks.",
    )
    parser.add_argument(
        "--package",
        type=str,
        default=None,
        help="Optional workspace package folder name being built (e.g., 'core' or 'plugins-workflows').",
    )
    parser.add_argument(
        "--releasing-packages",
        type=str,
        default=None,
        help="Optional JSON array or comma-separated list of workspace packages in the release plan.",
    )
    parser.add_argument(
        "--pypi-base-url",
        type=str,
        default=None,
        help="PyPI base URL for companion publication checks (defaults to PYPI_BASE_URL env var or https://pypi.org).",
    )
    return parser.parse_args(argv)


def _parse_releasing_packages_arg(raw: str | None) -> list[str] | None:
    if raw is None or not raw.strip():
        return None
    stripped = raw.strip()
    if stripped.startswith("["):
        parsed = json.loads(stripped)
        if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
            raise ConsumptionValidationError(
                f"Expected JSON array of strings for --releasing-packages, got {raw!r}"
            )
        return list(parsed)
    return [part.strip() for part in stripped.split(",") if part.strip()]


def main(argv: Sequence[str] | None = None) -> None:
    args = parse_args(argv)
    if args.verify_release:
        try:
            if args.wheel_dir is None:
                raise ConsumptionValidationError(
                    "--verify-release requires --wheel-dir pointing to built wheel artifacts."
                )
            releasing_pkgs = _parse_releasing_packages_arg(args.releasing_packages)
            verify_release_distribution(
                args.wheel_dir,
                package=args.package,
                releasing_packages=releasing_pkgs,
                repo_root=ROOT,
                packages_dir=PACKAGES_DIR,
                manifest_path=MANIFEST_PATH,
                uv_lock_path=UV_LOCK_PATH,
                pypi_base_url=args.pypi_base_url,
            )
        except Exception as e:
            print(f"FAILED release compatibility validation: {e}", file=sys.stderr)
            sys.exit(1)
        print("\nRELEASE COMPATIBILITY VALIDATION PASSED")
        return

    scenarios = build_scenarios()
    effective_sdist_dir = args.sdist_dir if args.sdist_dir is not None else args.wheel_dir
    try:
        verify_manifest_extra_coverage(scenarios, PACKAGES_DIR)
        with (
            tempfile.TemporaryDirectory(prefix="imednet-consumption-wheels-") as tmp_wheels,
            tempfile.TemporaryDirectory(prefix="imednet-consumption-sdists-") as tmp_sdists,
        ):
            dist_dir = Path(tmp_wheels)
            sdist_dir = Path(tmp_sdists)
            prepare_wheels(dist_dir, args.wheel_dir, require_prebuilt=args.require_prebuilt)
            prepare_sdists(sdist_dir, effective_sdist_dir, require_prebuilt=args.require_prebuilt)
            verify_wheel_metadata(dist_dir, PACKAGES_DIR)
            verify_wheel_py_typed(dist_dir, PACKAGES_DIR)
            if MANIFEST_PATH.is_file():
                tighten_dependencies.verify_wheels(
                    [dist_dir],
                    tighten_dependencies.get_internal_packages(MANIFEST_PATH),
                    base_dir=ROOT,
                )
            verify_wheel_spi_compatibility(
                dist_dir,
                packages_dir=PACKAGES_DIR,
                repo_root=ROOT,
            )
            core_wheel = _find_wheel_for_package(dist_dir, "imednet")
            if core_wheel is not None:
                verify_published_plugin_tags_against_core(
                    core_wheel,
                    repo_root=ROOT,
                    manifest_path=MANIFEST_PATH,
                    packages_dir=PACKAGES_DIR,
                    uv_lock_path=UV_LOCK_PATH,
                    pypi_base_url=args.pypi_base_url,
                )
            verify_sdists(sdist_dir, PACKAGES_DIR)
            verify_sdist_clean_room_rebuilds(
                sdist_dir,
                packages_dir=PACKAGES_DIR,
                uv_lock_path=UV_LOCK_PATH,
            )
            verify_wheel_mypy_strict(
                dist_dir,
                packages_dir=PACKAGES_DIR,
                uv_lock_path=UV_LOCK_PATH,
            )

            for scenario in scenarios:
                try:
                    validate_scenario(
                        scenario["name"],
                        scenario["install"],
                        scenario["smoke"],
                        dist_dir,
                    )
                except Exception as e:
                    print(f"FAILED scenario {scenario['name']}: {e}")
                    sys.exit(1)
    except Exception as e:
        print(f"FAILED consumption validation: {e}")
        sys.exit(1)

    print("\nALL SCENARIOS PASSED")


if __name__ == "__main__":
    main()
