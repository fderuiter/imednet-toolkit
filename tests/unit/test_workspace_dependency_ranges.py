"""Catch release metadata that cannot install the checked-in package set."""

import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[2]


def test_workspace_dependency_ranges_accept_checked_in_versions():
    projects = [
        tomllib.loads(path.read_text())["project"]
        for path in (ROOT / "packages").glob("*/pyproject.toml")
    ]
    versions = {canonicalize_name(p["name"]): p["version"] for p in projects}
    checked = set()
    for project in projects:
        dependencies = list(project.get("dependencies", []))
        for extra in project.get("optional-dependencies", {}).values():
            dependencies.extend(extra)
        for dependency in dependencies:
            requirement = Requirement(dependency)
            name = canonicalize_name(requirement.name)
            if name in versions:
                checked.add(project["name"])
                assert requirement.specifier.contains(versions[name]), (
                    f"{project['name']} requires {requirement}, but {name} is {versions[name]}"
                )
    assert {
        "imednet-workflows",
        "imednet-plugins-sinks",
        "apache-airflow-providers-imednet",
    } <= checked


def test_snowflake_extras_declare_connector_and_pyarrow():
    """Confirm Snowflake extras declare snowflake-connector-python alongside pyarrow while keeping default dev env independent."""
    import importlib.metadata

    root_pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    root_project = root_pyproject["project"]
    core_pyproject = tomllib.loads((ROOT / "packages" / "core" / "pyproject.toml").read_text())[
        "project"
    ]
    sinks_pyproject = tomllib.loads(
        (ROOT / "packages" / "plugins-sinks" / "pyproject.toml").read_text()
    )["project"]

    def _pkg_names(entries: list[str]) -> set[str]:
        return {canonicalize_name(Requirement(item).name) for item in entries}

    # Default workspace and Hatch default test environments must remain independent of Snowflake drivers
    default_env_entries = [
        *root_project.get("dependencies", []),
        *root_project.get("optional-dependencies", {}).get("dev", []),
        *root_project.get("optional-dependencies", {}).get("docs", []),
        *root_pyproject.get("dependency-groups", {}).get("dev", []),
        *root_pyproject.get("dependency-groups", {}).get("docs", []),
        *root_pyproject["tool"]["hatch"]["envs"]["default"].get("dependencies", []),
        *core_project_deps(core_pyproject),
        *core_project_deps(sinks_pyproject),
    ]
    assert "snowflake-connector-python" not in _pkg_names(default_env_entries)
    dev_group_names = _pkg_names(root_pyproject["dependency-groups"]["dev"])
    cli_extra_names = _pkg_names(core_pyproject["optional-dependencies"]["cli"])
    assert cli_extra_names <= dev_group_names

    core_sf_reqs = {
        canonicalize_name(req.name): req
        for req in (
            Requirement(item) for item in core_pyproject["optional-dependencies"]["snowflake"]
        )
    }
    assert {
        "imednet-plugins-sinks",
        "snowflake-connector-python",
        "pyarrow",
    } <= set(core_sf_reqs)
    assert core_sf_reqs["snowflake-connector-python"].specifier.contains("3.0.0")
    assert core_sf_reqs["pyarrow"].specifier.contains("14.0.1")

    sinks_sf = _pkg_names(sinks_pyproject["optional-dependencies"]["snowflake"])
    assert {"snowflake-connector-python", "pyarrow"} <= sinks_sf

    sinks_all = _pkg_names(sinks_pyproject["optional-dependencies"]["all"])
    assert {"snowflake-connector-python", "pyarrow"} <= sinks_all

    # Verify installed distribution metadata markers without importing optional Snowflake drivers
    def _active_dist_pkg_names(dist_name: str, extra: str) -> set[str]:
        reqs = [Requirement(raw) for raw in (importlib.metadata.requires(dist_name) or [])]
        return {
            canonicalize_name(req.name)
            for req in reqs
            if req.marker is None or req.marker.evaluate({"extra": extra})
        }

    assert "snowflake-connector-python" not in _active_dist_pkg_names("imednet", "")
    assert "snowflake-connector-python" not in _active_dist_pkg_names("imednet-plugins-sinks", "")
    assert {"snowflake-connector-python", "pyarrow"} <= _active_dist_pkg_names(
        "imednet", "snowflake"
    )
    assert {"snowflake-connector-python", "pyarrow"} <= _active_dist_pkg_names(
        "imednet-plugins-sinks", "snowflake"
    )
    assert {"snowflake-connector-python", "pyarrow"} <= _active_dist_pkg_names(
        "imednet-plugins-sinks", "all"
    )

    # Verify lockfile resolution wires snowflake-connector-python only via optional extras
    locked = tomllib.loads((ROOT / "uv.lock").read_text())
    by_name = {canonicalize_name(pkg["name"]): pkg for pkg in locked["package"]}
    assert "snowflake-connector-python" in by_name

    workspace_locked = by_name["imednet-workspace"]
    workspace_dev_names = {
        canonicalize_name(dep["name"])
        for group_table in (
            workspace_locked.get("optional-dependencies", {}),
            workspace_locked.get("dev-dependencies", {}),
        )
        for group in group_table.values()
        for dep in group
    }
    assert "snowflake-connector-python" not in workspace_dev_names

    core_locked_sf = {
        canonicalize_name(dep["name"])
        for dep in by_name["imednet"]["optional-dependencies"]["snowflake"]
    }
    assert {"snowflake-connector-python", "pyarrow"} <= core_locked_sf

    sinks_locked_opts = by_name["imednet-plugins-sinks"]["optional-dependencies"]
    for extra_name in ("snowflake", "all"):
        locked_names = {canonicalize_name(dep["name"]) for dep in sinks_locked_opts[extra_name]}
        assert {"snowflake-connector-python", "pyarrow"} <= locked_names


UPPER_BOUND_OPERATORS = frozenset({"<", "<=", "~=", "=="})


def _find_external_dependency_specifier_violations(
    root: Path,
) -> tuple[list[str], list[str]]:
    """Return (unpinned, unbounded) external dependency violations under *root*.

    All external dependencies across workspace package manifests and root
    ``pyproject.toml`` must declare a non-empty version specifier. Published
    package manifests under ``packages/*/pyproject.toml`` must additionally
    declare at least one upper-bounding operator (``<``, ``<=``, ``~=``, or
    ``==``).
    """
    package_manifests = sorted((root / "packages").glob("*/pyproject.toml"))
    root_manifest = root / "pyproject.toml"
    internal_packages = {
        canonicalize_name(tomllib.loads(path.read_text())["project"]["name"])
        for path in package_manifests
    }
    root_data = tomllib.loads(root_manifest.read_text())
    if "name" in root_data.get("project", {}):
        internal_packages.add(canonicalize_name(root_data["project"]["name"]))

    unpinned: list[str] = []
    unbounded: list[str] = []

    def _check_entries(
        manifest_path: Path,
        section: str,
        entries: list[object],
        *,
        require_upper_bound: bool,
    ) -> None:
        rel_path = manifest_path.relative_to(root).as_posix()
        for entry in entries:
            if not isinstance(entry, str):
                continue
            requirement = Requirement(entry)
            if canonicalize_name(requirement.name) in internal_packages:
                continue
            if not requirement.specifier:
                unpinned.append(f"{rel_path} [{section}]: {entry}")
                continue
            if require_upper_bound and not any(
                spec.operator in UPPER_BOUND_OPERATORS for spec in requirement.specifier
            ):
                unbounded.append(f"{rel_path} [{section}]: {entry}")

    for path in [*package_manifests, root_manifest]:
        is_published_package = path != root_manifest
        data = tomllib.loads(path.read_text())
        project = data.get("project", {})
        _check_entries(
            path,
            "project.dependencies",
            project.get("dependencies", []),
            require_upper_bound=is_published_package,
        )
        for extra, entries in project.get("optional-dependencies", {}).items():
            _check_entries(
                path,
                f"project.optional-dependencies.{extra}",
                entries,
                require_upper_bound=is_published_package,
            )
        if not is_published_package:
            for group, entries in data.get("dependency-groups", {}).items():
                _check_entries(
                    path,
                    f"dependency-groups.{group}",
                    entries,
                    require_upper_bound=False,
                )

    return unpinned, unbounded


def test_external_dependencies_declare_version_specifiers():
    """Reject unpinned external dependencies and unbounded published package dependencies."""
    unpinned, unbounded = _find_external_dependency_specifier_violations(ROOT)

    assert not unpinned, "Unpinned external dependencies found:\n" + "\n".join(unpinned)
    assert not unbounded, (
        "Published package external dependencies missing an upper bound "
        f"(expected one of {sorted(UPPER_BOUND_OPERATORS)}):\n" + "\n".join(unbounded)
    )


def test_published_package_upper_bound_enforcement(tmp_path: Path):
    """Ensure published package manifests require upper bounds while root groups do not."""
    pkg_dir = tmp_path / "packages" / "sample"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "pyproject.toml").write_text(
        '[project]\n'
        'name = "sample-pkg"\n'
        'version = "1.0.0"\n'
        'dependencies = [\n'
        '    "bounded-lt>=1.0.0,<2.0.0",\n'
        '    "bounded-le>=1.0.0,<=1.9.0",\n'
        '    "bounded-compat~=1.2",\n'
        '    "bounded-exact==1.2.3",\n'
        '    "unbounded-runtime>=1.0.0",\n'
        ']\n'
        '[project.optional-dependencies]\n'
        'extra = ["unbounded-extra>=2.0.0", "unpinned-extra"]\n'
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\n'
        'name = "sample-workspace"\n'
        'version = "0.1.0"\n'
        '[dependency-groups]\n'
        'dev = ["dev-tool>=1.0.0"]\n'
    )

    unpinned, unbounded = _find_external_dependency_specifier_violations(tmp_path)

    assert unpinned == [
        "packages/sample/pyproject.toml [project.optional-dependencies.extra]: unpinned-extra"
    ]
    assert unbounded == [
        "packages/sample/pyproject.toml [project.dependencies]: unbounded-runtime>=1.0.0",
        "packages/sample/pyproject.toml [project.optional-dependencies.extra]: "
        "unbounded-extra>=2.0.0",
    ]


def core_project_deps(project_table: dict) -> list[str]:
    """Return base dependencies declared on a project table."""
    return list(project_table.get("dependencies", []))
