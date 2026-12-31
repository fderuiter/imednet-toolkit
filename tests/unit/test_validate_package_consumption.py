"""Unit tests for isolated package and extras consumption validation."""

from __future__ import annotations

import http.server
import io
import json
import subprocess
import sys
import tarfile
import threading
import urllib.error
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from scripts import validate_package_consumption as vpc


def _write_fake_workspace(root: Path) -> tuple[Path, Path, dict[str, Path]]:
    packages_dir = root / "packages"
    specs = [
        (
            "core",
            "imednet",
            "1.1.0",
            ["pydantic>=2.0"],
            {"cli": ["python-dotenv"], "tui": ["imednet-tui"]},
        ),
        (
            "plugins-sinks",
            "imednet-plugins-sinks",
            "1.0.1",
            ["imednet>=1.0.0,<2.0.0"],
            {"mongodb": ["pymongo"]},
        ),
        ("plugins-tui", "imednet-tui", "1.0.0", ["imednet>=1.0.0,<2.0.0"], {}),
        ("plugins-workflows", "imednet-workflows", "1.1.0", ["imednet>=1.0.0,<2.0.0"], {}),
        (
            "providers-airflow",
            "apache-airflow-providers-imednet",
            "1.1.0",
            ["imednet>=1.0.0,<2.0.0", "imednet-workflows>=1.0.0,<2.0.0"],
            {"sinks": ["imednet-plugins-sinks"]},
        ),
    ]
    manifest_data: dict[str, str] = {}
    pyproject_paths: dict[str, Path] = {}

    for folder, pkg_name, version, deps, extras in specs:
        pkg_dir = packages_dir / folder
        pkg_dir.mkdir(parents=True)
        manifest_data[f"packages/{folder}"] = version
        lines = [
            "[project]",
            f'name = "{pkg_name}"',
            f'version = "{version}"',
            f"dependencies = {json.dumps(deps)}",
        ]
        if extras:
            lines.append("[project.optional-dependencies]")
            for extra_name, extra_deps in extras.items():
                lines.append(f"{extra_name} = {json.dumps(extra_deps)}")
        pyproject = pkg_dir / "pyproject.toml"
        pyproject.write_text("\n".join(lines) + "\n", encoding="utf-8")
        pyproject_paths[folder] = pyproject

    manifest_path = root / ".release-please-manifest.json"
    manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")
    return packages_dir, manifest_path, pyproject_paths


def test_checked_in_manifests_have_complete_isolated_scenarios() -> None:
    extras = vpc.collect_manifest_extras()
    expected_packages_with_extras = {
        "imednet",
        "imednet-plugins-sinks",
        "apache-airflow-providers-imednet",
    }
    assert expected_packages_with_extras <= set(extras)
    for pkg_name in expected_packages_with_extras:
        assert extras[pkg_name], f"Expected declared extras for {pkg_name}"

    scenarios = vpc.build_scenarios()
    vpc.verify_manifest_extra_coverage(scenarios)

    expected_extra_installs = {
        (f"{pkg_name}[{extra_name}]",)
        for pkg_name, pkg_extras in extras.items()
        for extra_name in pkg_extras
    }
    actual_extra_installs = {
        tuple(s["install"]) for s in scenarios if len(s["install"]) == 1 and "[" in s["install"][0]
    }
    assert actual_extra_installs == expected_extra_installs

    by_install = {tuple(s["install"]): s for s in scenarios}
    for key in sorted(expected_extra_installs):
        smoke = by_install[key]["smoke"]
        assert any(chk.get("expect_fail") for chk in smoke), (
            f"Scenario for {key[0]} should include negative import assertions"
        )


def test_core_duckdb_and_cli_scenarios_assert_positive_and_negative_imports() -> None:
    by_name = {s["name"]: s for s in vpc.build_scenarios()}

    duckdb_cmds = {(c["cmd"], c.get("expect_fail", False)) for c in by_name["core-duckdb"]["smoke"]}
    assert ("import duckdb", False) in duckdb_cmds
    assert ("import imednet_workflows", True) in duckdb_cmds
    assert ("import imednet_sinks", True) in duckdb_cmds
    assert ("import imednet_tui", True) in duckdb_cmds

    cli_cmds = {(c["cmd"], c.get("expect_fail", False)) for c in by_name["core-cli"]["smoke"]}
    assert ("import dotenv", False) in cli_cmds
    assert ("import pythonjsonlogger", False) in cli_cmds
    assert ("import pygments", False) in cli_cmds
    assert ("import imednet_workflows", True) in cli_cmds
    assert ("import imednet_sinks", True) in cli_cmds
    assert ("import imednet_tui", True) in cli_cmds

    crypto_cmds = {(c["cmd"], c.get("expect_fail", False)) for c in by_name["core-crypto"]["smoke"]}
    assert ("import cryptography.fernet", False) in crypto_cmds
    assert ("import imednet_workflows", True) in crypto_cmds
    assert ("import imednet_sinks", True) in crypto_cmds
    assert ("import imednet_tui", True) in crypto_cmds

    keyring_cmds = {
        (c["cmd"], c.get("expect_fail", False)) for c in by_name["core-keyring"]["smoke"]
    }
    assert ("import keyring", False) in keyring_cmds
    assert ("import imednet_workflows", True) in keyring_cmds
    assert ("import imednet_sinks", True) in keyring_cmds
    assert ("import imednet_tui", True) in keyring_cmds


def test_verify_manifest_extra_coverage_rejects_missing_or_weak_scenarios(tmp_path: Path) -> None:
    packages_dir, _, _ = _write_fake_workspace(tmp_path)
    full_scenarios = [
        {"name": "cli", "install": ["imednet[cli]"], "smoke": [{"cmd": "import dotenv"}]},
        {"name": "tui", "install": ["imednet[tui]"], "smoke": [{"cmd": "import imednet_tui"}]},
        {
            "name": "mongo",
            "install": ["imednet-plugins-sinks[mongodb]"],
            "smoke": [{"cmd": "import pymongo"}],
        },
        {
            "name": "sinks",
            "install": ["apache-airflow-providers-imednet[sinks]"],
            "smoke": [{"cmd": "import imednet_sinks"}],
        },
    ]
    vpc.verify_manifest_extra_coverage(full_scenarios, packages_dir)

    # Missing an extra fails
    with pytest.raises(vpc.ConsumptionValidationError, match="imednet\\[tui\\]"):
        vpc.verify_manifest_extra_coverage(full_scenarios[:1] + full_scenarios[2:], packages_dir)

    # Preinstalling extra workspace packages fails
    preinstalled = [
        {
            "name": "cli",
            "install": ["imednet-workflows", "imednet[cli]"],
            "smoke": [{"cmd": "import dotenv"}],
        },
        *full_scenarios[1:],
    ]
    with pytest.raises(vpc.ConsumptionValidationError, match="in isolation"):
        vpc.verify_manifest_extra_coverage(preinstalled, packages_dir)

    # Help-only smoke check fails
    help_only = [
        {"name": "cli", "install": ["imednet[cli]"], "smoke": [{"cmd": "imednet --help"}]},
        *full_scenarios[1:],
    ]
    with pytest.raises(vpc.ConsumptionValidationError, match="non-help"):
        vpc.verify_manifest_extra_coverage(help_only, packages_dir)

    # Empty smoke check fails
    empty_smoke = [
        {"name": "cli", "install": ["imednet[cli]"], "smoke": []},
        *full_scenarios[1:],
    ]
    with pytest.raises(vpc.ConsumptionValidationError, match="no smoke checks"):
        vpc.verify_manifest_extra_coverage(empty_smoke, packages_dir)

    # Undeclared extra fails
    undeclared = [
        *full_scenarios,
        {"name": "bogus", "install": ["imednet[bogus]"], "smoke": [{"cmd": "import imednet"}]},
    ]
    with pytest.raises(vpc.ConsumptionValidationError, match="undeclared extra"):
        vpc.verify_manifest_extra_coverage(undeclared, packages_dir)


def test_prepare_wheels_skips_builds_when_all_wheels_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    packages_dir, manifest_path, pyprojects = _write_fake_workspace(tmp_path)
    original_contents = {k: p.read_text(encoding="utf-8") for k, p in pyprojects.items()}

    wheel_dir = tmp_path / "prebuilt"
    wheel_dir.mkdir()
    for prefix in (
        "imednet-1.1.0",
        "imednet_plugins_sinks-1.0.1",
        "imednet_tui-1.0.0",
        "imednet_workflows-1.1.0",
        "apache_airflow_providers_imednet-1.1.0",
    ):
        (wheel_dir / f"{prefix}-py3-none-any.whl").write_bytes(b"wheel")

    build_calls: list[str] = []
    monkeypatch.setattr(
        vpc,
        "_build_single_wheel",
        lambda uv_bin, pkg_path, dist_dir: build_calls.append(pkg_path.name),
    )

    staging_dir = tmp_path / "staging"
    built = vpc.prepare_wheels(
        staging_dir,
        wheel_dir,
        packages_dir=packages_dir,
        manifest_path=manifest_path,
    )

    assert built == []
    assert build_calls == []
    assert len(list(staging_dir.glob("*.whl"))) == 5
    for k, p in pyprojects.items():
        assert p.read_text(encoding="utf-8") == original_contents[k]
        assert not p.with_suffix(".toml.bak").exists()


def test_prepare_wheels_partial_wheel_dir_builds_only_missing_and_restores_manifests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    packages_dir, manifest_path, pyprojects = _write_fake_workspace(tmp_path)
    original_contents = {k: p.read_text(encoding="utf-8") for k, p in pyprojects.items()}

    wheel_dir = tmp_path / "partial_prebuilt"
    wheel_dir.mkdir()
    (wheel_dir / "imednet-1.1.0-py3-none-any.whl").write_bytes(b"core-wheel")

    tightened_during_build: dict[str, str] = {}

    def fake_build(uv_bin: str, pkg_path: Path, dist_dir: Path) -> None:
        tightened_during_build[pkg_path.name] = (pkg_path / "pyproject.toml").read_text(
            encoding="utf-8"
        )
        norm = vpc._normalize_wheel_prefix(pkg_path.name)
        (dist_dir / f"{norm}-1.0.0-py3-none-any.whl").write_bytes(b"built")

    monkeypatch.setattr(vpc, "_resolve_uv", lambda: "/usr/bin/uv")
    monkeypatch.setattr(vpc, "_build_single_wheel", fake_build)

    staging_dir = tmp_path / "staging"
    built = vpc.prepare_wheels(
        staging_dir,
        wheel_dir,
        packages_dir=packages_dir,
        manifest_path=manifest_path,
    )

    assert built == ["plugins-sinks", "plugins-tui", "plugins-workflows", "providers-airflow"]
    assert "core" not in tightened_during_build
    # Internal lower and upper bounds were tightened before building missing packages
    assert "imednet>=1.1.0,<2.0.0" in tightened_during_build["plugins-sinks"]
    assert "imednet>=1.1.0,<2.0.0" in tightened_during_build["plugins-tui"]
    assert "imednet>=1.1.0,<2.0.0" in tightened_during_build["plugins-workflows"]
    assert "imednet>=1.1.0,<2.0.0" in tightened_during_build["providers-airflow"]
    assert "imednet-workflows>=1.1.0,<2.0.0" in tightened_during_build["providers-airflow"]
    assert "imednet-plugins-sinks>=1.0.1,<2.0.0" in tightened_during_build["providers-airflow"]

    # All manifests restored cleanly afterward
    for k, p in pyprojects.items():
        assert p.read_text(encoding="utf-8") == original_contents[k]
        assert not p.with_suffix(".toml.bak").exists()


def test_prepare_wheels_restores_manifests_on_build_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    packages_dir, manifest_path, pyprojects = _write_fake_workspace(tmp_path)
    original_contents = {k: p.read_text(encoding="utf-8") for k, p in pyprojects.items()}

    def failing_build(uv_bin: str, pkg_path: Path, dist_dir: Path) -> None:
        raise subprocess.CalledProcessError(1, ["uv", "build"])

    monkeypatch.setattr(vpc, "_resolve_uv", lambda: "/usr/bin/uv")
    monkeypatch.setattr(vpc, "_build_single_wheel", failing_build)

    with pytest.raises(subprocess.CalledProcessError):
        vpc.prepare_wheels(
            tmp_path / "staging",
            tmp_path / "nonexistent-wheel-dir",
            packages_dir=packages_dir,
            manifest_path=manifest_path,
        )

    for k, p in pyprojects.items():
        assert p.read_text(encoding="utf-8") == original_contents[k]
        assert not p.with_suffix(".toml.bak").exists()


def test_main_exits_nonzero_when_manifest_coverage_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vpc, "build_scenarios", list)
    with pytest.raises(SystemExit) as exc_info:
        vpc.main([])
    assert exc_info.value.code == 1


def _write_typed_wheel(
    wheel_path: Path,
    *,
    dist_name: str,
    import_pkg: str,
    include_py_typed: bool = True,
    include_typed_classifier: bool = True,
) -> None:
    dist_info = f"{vpc._normalize_wheel_prefix(dist_name)}-1.0.0.dist-info"
    classifiers = list(vpc.REQUIRED_PYTHON_CLASSIFIERS)
    if include_typed_classifier:
        classifiers.append(vpc.TYPED_CLASSIFIER)
    cls_block = "".join(f"Classifier: {c}\n" for c in classifiers)
    metadata = (
        f"Metadata-Version: 2.4\n"
        f"Name: {dist_name}\n"
        f"Version: 1.0.0\n"
        f"License-Expression: MIT\n"
        f"Description-Content-Type: text/markdown\n"
        f"{cls_block}\n"
        f"# {dist_name}\n"
    )
    with zipfile.ZipFile(wheel_path, "w") as zf:
        zf.writestr(f"{dist_info}/METADATA", metadata)
        zf.writestr(f"{import_pkg}/__init__.py", "VALUE: int = 1\n")
        if include_py_typed:
            zf.writestr(f"{import_pkg}/py.typed", "")


def test_verify_wheel_py_typed_enforces_marker_and_classifier_across_all_five_packages(
    tmp_path: Path,
) -> None:
    packages_dir, _, pyprojects = _write_fake_workspace(tmp_path)
    import_map = {
        "core": ("imednet", "imednet"),
        "plugins-sinks": ("imednet-plugins-sinks", "imednet_sinks"),
        "plugins-tui": ("imednet-tui", "imednet_tui"),
        "plugins-workflows": ("imednet-workflows", "imednet_workflows"),
        "providers-airflow": (
            "apache-airflow-providers-imednet",
            "apache_airflow_providers_imednet",
        ),
    }
    for folder, (_, import_pkg) in import_map.items():
        with pyprojects[folder].open("a", encoding="utf-8") as fh:
            fh.write(
                f'\n[tool.hatch.build.targets.wheel]\npackages = ["src/{import_pkg}"]\n'
                f'artifacts = ["src/{import_pkg}/py.typed"]\n'
            )

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    for dist_name, import_pkg in import_map.values():
        wheel_name = f"{vpc._normalize_wheel_prefix(dist_name)}-1.0.0-py3-none-any.whl"
        _write_typed_wheel(dist_dir / wheel_name, dist_name=dist_name, import_pkg=import_pkg)

    vpc.verify_wheel_py_typed(dist_dir, packages_dir=packages_dir)

    # Omit imednet_sinks/py.typed -> fails with ConsumptionValidationError
    sinks_wheel = dist_dir / "imednet_plugins_sinks-1.0.0-py3-none-any.whl"
    _write_typed_wheel(
        sinks_wheel,
        dist_name="imednet-plugins-sinks",
        import_pkg="imednet_sinks",
        include_py_typed=False,
    )
    with pytest.raises(vpc.ConsumptionValidationError, match="imednet_sinks/py.typed"):
        vpc.verify_wheel_py_typed(dist_dir, packages_dir=packages_dir)

    # Restore py.typed, omit Typing :: Typed classifier -> fails
    _write_typed_wheel(
        sinks_wheel,
        dist_name="imednet-plugins-sinks",
        import_pkg="imednet_sinks",
        include_py_typed=True,
        include_typed_classifier=False,
    )
    with pytest.raises(vpc.ConsumptionValidationError, match="Typing :: Typed"):
        vpc.verify_wheel_py_typed(dist_dir, packages_dir=packages_dir)


def _write_typed_sdist(
    sdist_path: Path,
    *,
    dist_name: str,
    import_pkg: str,
    version: str = "1.0.0",
    include_py_typed: bool = True,
    include_typed_classifier: bool = True,
    hatchling_req: str = "hatchling>=1.27.0,<2.0.0",
    extra_files: dict[str, str] | None = None,
    unsafe_member_name: str | None = None,
) -> None:
    top_dir = f"{vpc._normalize_wheel_prefix(dist_name)}-{version}"
    classifiers = list(vpc.REQUIRED_PYTHON_CLASSIFIERS)
    if include_typed_classifier:
        classifiers.append(vpc.TYPED_CLASSIFIER)
    cls_lines = ",\n".join(f'    "{c}"' for c in classifiers)
    cls_headers = "".join(f"Classifier: {c}\n" for c in classifiers)
    pkg_info = (
        f"Metadata-Version: 2.4\n"
        f"Name: {dist_name}\n"
        f"Version: {version}\n"
        f"License-Expression: MIT\n"
        f"Description-Content-Type: text/markdown\n"
        f"{cls_headers}\n"
        f"# {dist_name}\n\nTyped sample distribution.\n"
    )
    pyproject = (
        f"[project]\n"
        f'name = "{dist_name}"\n'
        f'version = "{version}"\n'
        f'description = "Sample typed package"\n'
        f'readme = "README.md"\n'
        f'license = "MIT"\n'
        f'requires-python = ">=3.12,<3.15"\n'
        f"classifiers = [\n{cls_lines}\n]\n\n"
        f"[build-system]\n"
        f'requires = ["{hatchling_req}"]\n'
        f'build-backend = "hatchling.build"\n\n'
        f"[tool.hatch.build.targets.wheel]\n"
        f'packages = ["src/{import_pkg}"]\n'
        f'artifacts = ["src/{import_pkg}/py.typed"]\n'
    )
    entries: dict[str, bytes] = {
        f"{top_dir}/PKG-INFO": pkg_info.encode("utf-8"),
        f"{top_dir}/pyproject.toml": pyproject.encode("utf-8"),
        f"{top_dir}/README.md": f"# {dist_name}\n\nTyped sample distribution.\n".encode("utf-8"),
        f"{top_dir}/src/{import_pkg}/__init__.py": b"VALUE: int = 42\n",
    }
    if include_py_typed:
        entries[f"{top_dir}/src/{import_pkg}/py.typed"] = b""
    for rel_path, content in (extra_files or {}).items():
        entries[f"{top_dir}/{rel_path}"] = content.encode("utf-8")
    if unsafe_member_name is not None:
        entries[unsafe_member_name] = b"bad"

    with tarfile.open(sdist_path, "w:gz") as tf:
        for arcname, payload in entries.items():
            info = tarfile.TarInfo(name=arcname)
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))


def test_prepare_wheels_and_sdists_enforce_require_prebuilt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    packages_dir, manifest_path, _ = _write_fake_workspace(tmp_path)
    prebuilt_dir = tmp_path / "prebuilt"
    prebuilt_dir.mkdir()
    (prebuilt_dir / "imednet_tui-1.0.0-py3-none-any.whl").write_bytes(b"tui-whl")
    (prebuilt_dir / "imednet_tui-1.0.0.tar.gz").write_bytes(b"tui-sdist")

    # Missing directory fails when --require-prebuilt is active
    with pytest.raises(vpc.ConsumptionValidationError, match="existing wheel directory"):
        vpc.prepare_wheels(
            tmp_path / "w1",
            None,
            packages_dir=packages_dir,
            manifest_path=manifest_path,
            require_prebuilt=True,
        )

    # Requiring all workspace packages fails when only plugins-tui is prebuilt
    with pytest.raises(vpc.ConsumptionValidationError, match="Missing required prebuilt wheel"):
        vpc.prepare_wheels(
            tmp_path / "w2",
            prebuilt_dir,
            packages_dir=packages_dir,
            manifest_path=manifest_path,
            require_prebuilt=[],
        )
    with pytest.raises(vpc.ConsumptionValidationError, match="Missing required prebuilt sdist"):
        vpc.prepare_sdists(
            tmp_path / "s2",
            prebuilt_dir,
            packages_dir=packages_dir,
            manifest_path=manifest_path,
            require_prebuilt=True,
        )

    # Unknown package token fails
    with pytest.raises(vpc.ConsumptionValidationError, match="Unknown workspace package"):
        vpc.prepare_wheels(
            tmp_path / "w3",
            prebuilt_dir,
            packages_dir=packages_dir,
            manifest_path=manifest_path,
            require_prebuilt=["nonexistent-pkg"],
        )

    # Scoped --require-prebuilt enforces plugins-tui prebuilt bytes and builds missing siblings
    monkeypatch.setattr(vpc, "_resolve_uv", lambda: "/usr/bin/uv")
    monkeypatch.setattr(
        vpc,
        "_build_single_wheel",
        lambda uv_bin, pkg_path, out_dir: (
            out_dir / f"{vpc._normalize_wheel_prefix(pkg_path.name)}-1.0.0-py3-none-any.whl"
        ).write_bytes(b"built-whl"),
    )
    monkeypatch.setattr(
        vpc,
        "_build_single_sdist",
        lambda uv_bin, pkg_path, out_dir: (
            out_dir / f"{vpc._normalize_wheel_prefix(pkg_path.name)}-1.0.0.tar.gz"
        ).write_bytes(b"built-sdist"),
    )

    built_wheels = vpc.prepare_wheels(
        tmp_path / "w4",
        prebuilt_dir,
        packages_dir=packages_dir,
        manifest_path=manifest_path,
        require_prebuilt=["plugins-tui"],
    )
    built_sdists = vpc.prepare_sdists(
        tmp_path / "s4",
        prebuilt_dir,
        packages_dir=packages_dir,
        manifest_path=manifest_path,
        require_prebuilt=["imednet-tui"],
    )
    assert "plugins-tui" not in built_wheels
    assert "plugins-tui" not in built_sdists
    assert (tmp_path / "w4" / "imednet_tui-1.0.0-py3-none-any.whl").read_bytes() == b"tui-whl"
    assert (tmp_path / "s4" / "imednet_tui-1.0.0.tar.gz").read_bytes() == b"tui-sdist"


def test_verify_sdists_inspects_py_typed_resources_hatchling_bounds_and_tar_safety(
    tmp_path: Path,
) -> None:
    sample_pkg = tmp_path / "packages" / "sample"
    src_dir = sample_pkg / "src" / "imednet_sample"
    (src_dir / "__pycache__").mkdir(parents=True)
    (src_dir / "__init__.py").write_text("VALUE: int = 42\n", encoding="utf-8")
    (src_dir / "py.typed").write_text("", encoding="utf-8")
    (src_dir / "schema.json").write_text("{}", encoding="utf-8")
    (src_dir / "__pycache__" / "__init__.cpython-312.pyc").write_bytes(b"bytecode")
    (sample_pkg / "pyproject.toml").write_text(
        '[project]\nname = "imednet-sample"\nversion = "1.0.0"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/imednet_sample"]\n',
        encoding="utf-8",
    )

    sdist_dir = tmp_path / "sdists"
    sdist_dir.mkdir()
    sdist_path = sdist_dir / "imednet_sample-1.0.0.tar.gz"

    _write_typed_sdist(
        sdist_path,
        dist_name="imednet-sample",
        import_pkg="imednet_sample",
        extra_files={"src/imednet_sample/schema.json": "{}"},
    )
    vpc.verify_sdists(sdist_dir, packages_dir=tmp_path / "packages")

    # Missing resource fails
    _write_typed_sdist(sdist_path, dist_name="imednet-sample", import_pkg="imednet_sample")
    with pytest.raises(vpc.ConsumptionValidationError, match="schema.json"):
        vpc.verify_sdists(sdist_dir, packages_dir=tmp_path / "packages")

    # Unpinned hatchling in sdist pyproject.toml fails
    _write_typed_sdist(
        sdist_path,
        dist_name="imednet-sample",
        import_pkg="imednet_sample",
        hatchling_req="hatchling",
        extra_files={"src/imednet_sample/schema.json": "{}"},
    )
    with pytest.raises(vpc.ConsumptionValidationError, match="hatchling version bounds"):
        vpc.verify_sdists(sdist_dir, packages_dir=tmp_path / "packages")

    # Unsafe tar member fails
    _write_typed_sdist(
        sdist_path,
        dist_name="imednet-sample",
        import_pkg="imednet_sample",
        extra_files={"src/imednet_sample/schema.json": "{}"},
        unsafe_member_name="../escape.py",
    )
    with pytest.raises(vpc.ConsumptionValidationError, match="unsafe tar member"):
        vpc.verify_sdists(sdist_dir, packages_dir=tmp_path / "packages")


def test_verify_sdist_clean_room_rebuilds_validates_rebuilt_wheels(tmp_path: Path) -> None:
    sample_pkg = tmp_path / "packages" / "sample"
    sample_pkg.mkdir(parents=True)
    (sample_pkg / "pyproject.toml").write_text(
        '[project]\nname = "imednet-sample"\nversion = "1.0.0"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/imednet_sample"]\n',
        encoding="utf-8",
    )
    sdist_dir = tmp_path / "sdists"
    sdist_dir.mkdir()
    sdist_path = sdist_dir / "imednet_sample-1.0.0.tar.gz"
    _write_typed_sdist(sdist_path, dist_name="imednet-sample", import_pkg="imednet_sample")

    valid_consumer = "from imednet_sample import VALUE\n\ndef check() -> int:\n    return VALUE\n"
    vpc.verify_sdist_clean_room_rebuilds(
        sdist_dir,
        packages_dir=tmp_path / "packages",
        uv_lock_path=tmp_path / "nonexistent.lock",
        consumer_source=valid_consumer,
    )

    invalid_consumer = "from imednet_sample import VALUE\n\ndef check() -> str:\n    return VALUE\n"
    with pytest.raises(vpc.ConsumptionValidationError, match="mypy --strict failed"):
        vpc.verify_sdist_clean_room_rebuilds(
            sdist_dir,
            packages_dir=tmp_path / "packages",
            uv_lock_path=tmp_path / "nonexistent.lock",
            consumer_source=invalid_consumer,
        )


def test_verify_wheel_mypy_strict_validates_typed_wheels_and_catches_type_errors(
    tmp_path: Path,
) -> None:
    pkgs_dir = tmp_path / "packages" / "sample"
    pkgs_dir.mkdir(parents=True)
    (pkgs_dir / "pyproject.toml").write_text(
        '[project]\nname = "imednet-sample"\nversion = "1.0.0"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/imednet_sample"]\n',
        encoding="utf-8",
    )
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    wheel_path = dist_dir / "imednet_sample-1.0.0-py3-none-any.whl"
    _write_typed_wheel(wheel_path, dist_name="imednet-sample", import_pkg="imednet_sample")
    with zipfile.ZipFile(wheel_path, "a") as zf:
        zf.writestr(
            "imednet_sample/WHEEL_TEST_DUMMY",
            "",
        )
        zf.writestr(
            "imednet_sample-1.0.0.dist-info/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        zf.writestr("imednet_sample-1.0.0.dist-info/RECORD", "")

    valid_consumer = "from imednet_sample import VALUE\n\ndef use_val() -> int:\n    return VALUE\n"
    vpc.verify_wheel_mypy_strict(
        dist_dir,
        packages_dir=tmp_path / "packages",
        uv_lock_path=tmp_path / "nonexistent.lock",
        consumer_source=valid_consumer,
    )

    invalid_consumer = (
        "from imednet_sample import VALUE\n\ndef bad_val() -> str:\n    return VALUE\n"
    )
    with pytest.raises(vpc.ConsumptionValidationError, match="mypy --strict failed"):
        vpc.verify_wheel_mypy_strict(
            dist_dir,
            packages_dir=tmp_path / "packages",
            uv_lock_path=tmp_path / "nonexistent.lock",
            consumer_source=invalid_consumer,
        )


def test_conftest_wheel_mode_gates_sys_path_and_architecture_resolves_repo_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util

    from tests.unit.architecture import test_architecture

    conftest_path = vpc.ROOT / "tests" / "conftest.py"
    local_core_src = str(vpc.ROOT / "packages" / "core" / "src")

    # Wheel mode (IMEDNET_TEST_WHEELS=1) does NOT inject local packages/*/src
    clean_sys_path = [p for p in sys.path if not p.startswith(str(vpc.ROOT / "packages"))]
    monkeypatch.setattr(sys, "path", list(clean_sys_path))
    monkeypatch.setenv("IMEDNET_TEST_WHEELS", "1")
    spec = importlib.util.spec_from_file_location("_conftest_wheel_probe", conftest_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert local_core_src not in sys.path

    # Unset IMEDNET_TEST_WHEELS preserves local source injection
    with monkeypatch.context() as m:
        m.setattr(sys, "path", list(clean_sys_path))
        m.delenv("IMEDNET_TEST_WHEELS", raising=False)
        spec_default = importlib.util.spec_from_file_location(
            "_conftest_default_probe", conftest_path
        )
        assert spec_default is not None and spec_default.loader is not None
        mod_default = importlib.util.module_from_spec(spec_default)
        spec_default.loader.exec_module(mod_default)
        assert local_core_src in sys.path

    # test_extensions_use_spi still scans workspace packages when imednet loads from site-packages
    fake_site_pkg = tmp_path / ".venv" / "lib" / "python3.12" / "site-packages" / "imednet"
    fake_site_pkg.mkdir(parents=True)
    fake_init = fake_site_pkg / "__init__.py"
    fake_init.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        test_architecture,
        "imednet",
        SimpleNamespace(__file__=str(fake_init)),
    )
    test_architecture.test_extensions_use_spi()


def _write_spi_extension_wheel(
    wheel_path: Path,
    *,
    dist_name: str = "imednet-workflows",
    import_pkg: str = "imednet_workflows",
    version: str = "1.2.0",
    requires_dist: list[str],
    module_source: str,
) -> Path:
    dist_info = f"{vpc._normalize_wheel_prefix(dist_name)}-{version}.dist-info"
    req_block = "".join(f"Requires-Dist: {r}\n" for r in requires_dist)
    metadata = (
        f"Metadata-Version: 2.4\n"
        f"Name: {dist_name}\n"
        f"Version: {version}\n"
        f"License-Expression: MIT\n"
        f"Description-Content-Type: text/markdown\n"
        f"{req_block}\n"
        f"# {dist_name}\n"
    )
    with zipfile.ZipFile(wheel_path, "w") as zf:
        zf.writestr(f"{dist_info}/METADATA", metadata)
        zf.writestr(
            f"{dist_info}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        zf.writestr(f"{dist_info}/RECORD", "")
        zf.writestr(f"{import_pkg}/__init__.py", module_source)
        zf.writestr(f"{import_pkg}/py.typed", "")
    return wheel_path


def test_verify_wheel_spi_compatibility_resolves_head_and_rejects_incompatible_bounds(
    tmp_path: Path,
) -> None:
    manifest = json.loads(vpc.MANIFEST_PATH.read_text(encoding="utf-8"))
    head_core_ver = manifest["packages/core"]
    head_upper = vpc.tighten_dependencies.compute_upper_bound(head_core_ver)

    ext_src = (
        "from typing import TYPE_CHECKING\n"
        "import imednet.spi as spi\n"
        "from imednet.spi import cli\n"
        "from imednet.spi.facade import AsyncImednetFacade, ImednetFacade\n"
        "from imednet.spi.cdisc import OdmAuditRecord, map_revisions_to_audit_records\n"
        "from imednet.spi.utils import normalize_utc_timestamp_bound\n"
        "_LAZY_ATTRS = {'is_async_facade': ('imednet.spi.utils', 'is_async_facade')}\n"
        "def _probe() -> object:\n"
        "    return (spi.export, cli.write_stdout, AsyncImednetFacade, ImednetFacade, "
        "OdmAuditRecord, map_revisions_to_audit_records, normalize_utc_timestamp_bound)\n"
    )

    valid_dir = tmp_path / "valid_head"
    valid_dir.mkdir()
    _write_spi_extension_wheel(
        valid_dir / f"imednet_workflows-{head_core_ver}-py3-none-any.whl",
        version=head_core_ver,
        requires_dist=[f"imednet>={head_core_ver},{head_upper}"],
        module_source=ext_src,
    )
    vpc.verify_wheel_spi_compatibility(valid_dir, packages_dir=vpc.PACKAGES_DIR, repo_root=vpc.ROOT)

    # Stale lower bound >=1.1.0 fails against git tag imednet-v1.1.0 (missing OdmAuditRecord etc.)
    if vpc._git_tag_exists("imednet-v1.1.0", vpc.ROOT):
        stale_dir = tmp_path / "stale_110"
        stale_dir.mkdir()
        _write_spi_extension_wheel(
            stale_dir / "imednet_workflows-1.2.0-py3-none-any.whl",
            requires_dist=["imednet>=1.1.0,<1.2.0"],
            module_source=ext_src,
        )
        with pytest.raises(
            vpc.ConsumptionValidationError, match="imported imednet.spi symbol\\(s\\) are missing"
        ):
            vpc.verify_wheel_spi_compatibility(
                stale_dir, packages_dir=vpc.PACKAGES_DIR, repo_root=vpc.ROOT
            )

    # Importing a nonexistent SPI symbol fails and main(--verify-release) exits non-zero
    missing_sym_dir = tmp_path / "missing_sym"
    missing_sym_dir.mkdir()
    _write_spi_extension_wheel(
        missing_sym_dir / f"imednet_workflows-{head_core_ver}-py3-none-any.whl",
        version=head_core_ver,
        requires_dist=[f"imednet>={head_core_ver},{head_upper}"],
        module_source="from imednet.spi import NonExistentSpiSymbol\n",
    )
    with pytest.raises(vpc.ConsumptionValidationError, match="NonExistentSpiSymbol"):
        vpc.verify_wheel_spi_compatibility(
            missing_sym_dir, packages_dir=vpc.PACKAGES_DIR, repo_root=vpc.ROOT
        )
    with pytest.raises(SystemExit) as exc_info:
        vpc.main(
            [
                "--verify-release",
                "--package",
                "plugins-workflows",
                "--releasing-packages",
                '["core", "plugins-workflows"]',
                "--wheel-dir",
                str(missing_sym_dir),
            ]
        )
    assert exc_info.value.code == 1

    # TYPE_CHECKING-only symbols in core are not treated as runtime SPI exports
    resolver = vpc.build_spi_export_resolver(
        {
            "imednet.spi": (
                "from typing import TYPE_CHECKING\n"
                "if TYPE_CHECKING:\n"
                "    from typing import Any as OnlyTypeChecking\n"
                "RuntimeExport = 1\n"
            )
        }
    )
    spi_exports = resolver("imednet.spi")
    assert spi_exports is not None
    assert "RuntimeExport" in spi_exports
    assert "OnlyTypeChecking" not in spi_exports

    # Accessing attributes on an exported SPI callable/class (async_export.__name__) succeeds,
    # whereas accessing a missing symbol on an SPI submodule (cli.nonexistent_cli_helper) fails
    cls_attr_dir = tmp_path / "cls_attr_ok"
    cls_attr_dir.mkdir()
    _write_spi_extension_wheel(
        cls_attr_dir / f"imednet_workflows-{head_core_ver}-py3-none-any.whl",
        version=head_core_ver,
        requires_dist=[f"imednet>={head_core_ver},{head_upper}"],
        module_source=(
            "import imednet.spi as spi\n"
            "from imednet.spi import async_export\n"
            "from imednet.spi.sinks import ExportSink\n"
            "NAMES = (async_export.__name__, spi.async_export.__name__, ExportSink.__name__)\n"
        ),
    )
    vpc.verify_wheel_spi_compatibility(
        cls_attr_dir, packages_dir=vpc.PACKAGES_DIR, repo_root=vpc.ROOT
    )

    bad_sub_attr_dir = tmp_path / "bad_sub_attr"
    bad_sub_attr_dir.mkdir()
    _write_spi_extension_wheel(
        bad_sub_attr_dir / f"imednet_workflows-{head_core_ver}-py3-none-any.whl",
        version=head_core_ver,
        requires_dist=[f"imednet>={head_core_ver},{head_upper}"],
        module_source="from imednet.spi import cli\nX = cli.nonexistent_cli_helper\n",
    )
    with pytest.raises(vpc.ConsumptionValidationError, match="nonexistent_cli_helper"):
        vpc.verify_wheel_spi_compatibility(
            bad_sub_attr_dir, packages_dir=vpc.PACKAGES_DIR, repo_root=vpc.ROOT
        )

    # Nonexistent SPI submodules and non-module ImportFrom targets must be rejected
    invalid_spi_import_cases = [
        (
            "missing_submodule",
            "from imednet.spi.nonexistent import MissingSymbol\n",
            "missing module 'imednet.spi.nonexistent'",
        ),
        (
            "missing_submodule_star",
            "from imednet.spi.nonexistent import *\n",
            "missing module 'imednet.spi.nonexistent'",
        ),
        (
            "missing_nested_submodule",
            "from imednet.spi.facade.also_missing import MissingSymbol\n",
            "missing module 'imednet.spi.facade.also_missing'",
        ),
        (
            "non_module_symbol_import_from_sinks",
            "from imednet.spi.sinks.ExportSink import Something\n",
            "missing module 'imednet.spi.sinks.ExportSink'",
        ),
        (
            "non_module_symbol_import_from_spi",
            "from imednet.spi.ExportSink import X\n",
            "missing module 'imednet.spi.ExportSink'",
        ),
    ]
    for case_name, bad_source, expected_match in invalid_spi_import_cases:
        bad_case_dir = tmp_path / case_name
        bad_case_dir.mkdir()
        _write_spi_extension_wheel(
            bad_case_dir / f"imednet_workflows-{head_core_ver}-py3-none-any.whl",
            version=head_core_ver,
            requires_dist=[f"imednet>={head_core_ver},{head_upper}"],
            module_source=bad_source,
        )
        with pytest.raises(vpc.ConsumptionValidationError, match=expected_match):
            vpc.verify_wheel_spi_compatibility(
                bad_case_dir, packages_dir=vpc.PACKAGES_DIR, repo_root=vpc.ROOT
            )

    # Parent-symbol fallback requires allow_parent_symbol_fallback=True AND symbol in parent exports
    fallback_resolver = vpc.build_spi_export_resolver(
        {
            "imednet.spi": "class SomeClass:\n    pass\n",
        }
    )
    assert (
        vpc._check_spi_reference(
            "ext.py",
            "imednet.spi.SomeClass",
            "__name__",
            fallback_resolver,
            allow_parent_symbol_fallback=True,
        )
        is None
    )
    assert (
        vpc._check_spi_reference(
            "ext.py",
            "imednet.spi.SomeClass",
            "__name__",
            fallback_resolver,
            allow_parent_symbol_fallback=False,
        )
        == "ext.py: missing module 'imednet.spi.SomeClass'"
    )
    assert (
        vpc._check_spi_reference(
            "ext.py",
            "imednet.spi.MissingClass",
            "__name__",
            fallback_resolver,
            allow_parent_symbol_fallback=True,
        )
        == "ext.py: missing module 'imednet.spi.MissingClass'"
    )

    # Standalone extension release when core does NOT co-release requires git tag imednet-v{lower_bound}
    untagged_dir = tmp_path / "untagged_core"
    untagged_dir.mkdir()
    _write_spi_extension_wheel(
        untagged_dir / "imednet_workflows-9.9.0-py3-none-any.whl",
        version="9.9.0",
        requires_dist=["imednet>=9.9.0,<9.10.0"],
        module_source="from imednet.spi.facade import ImednetFacade\n",
    )
    with pytest.raises(vpc.ConsumptionValidationError, match="imednet-v9.9.0"):
        vpc.verify_wheel_spi_compatibility(
            untagged_dir,
            packages_dir=vpc.PACKAGES_DIR,
            repo_root=vpc.ROOT,
            require_core_tag=True,
        )


def test_verify_published_plugin_tags_against_core_allows_minor_and_flags_major_or_spi_break(
    tmp_path: Path,
) -> None:
    git_bin = vpc.shutil.which("git")
    uv_bin = vpc.shutil.which("uv")
    assert git_bin is not None and uv_bin is not None

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    subprocess.run([git_bin, "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        [git_bin, "config", "user.email", "test@example.com"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [git_bin, "config", "user.name", "Test"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )

    def _write_pkg(
        folder: str,
        dist_name: str,
        import_pkg: str,
        ver: str,
        deps: list[str],
        *,
        spi_body: str = "class SpiToken:\n    pass\n",
    ) -> Path:
        pkg_dir = repo_dir / "packages" / folder
        src_pkg = pkg_dir / "src" / import_pkg
        src_pkg.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "README.md").write_text(f"# {dist_name}\n", encoding="utf-8")
        (src_pkg / "py.typed").write_text("", encoding="utf-8")
        if dist_name == "imednet":
            spi_dir = src_pkg / "spi"
            spi_dir.mkdir(exist_ok=True)
            (src_pkg / "__init__.py").write_text(f'__version__ = "{ver}"\n', encoding="utf-8")
            (spi_dir / "__init__.py").write_text(spi_body, encoding="utf-8")
        else:
            (src_pkg / "__init__.py").write_text(
                "from imednet.spi import SpiToken\nTOKEN = SpiToken\n", encoding="utf-8"
            )
        (pkg_dir / "pyproject.toml").write_text(
            "[build-system]\n"
            'requires = ["hatchling"]\n'
            'build-backend = "hatchling.build"\n\n'
            "[project]\n"
            f'name = "{dist_name}"\n'
            f'version = "{ver}"\n'
            'readme = "README.md"\n'
            'license = "MIT"\n'
            'requires-python = ">=3.12,<3.15"\n'
            f"dependencies = {json.dumps(deps)}\n\n"
            "[tool.hatch.build.targets.wheel]\n"
            f'packages = ["src/{import_pkg}"]\n',
            encoding="utf-8",
        )
        return pkg_dir

    core_dir = _write_pkg("core", "imednet", "imednet", "2.1.0", [])
    _write_pkg("plugins-tui", "imednet-tui", "imednet_tui", "1.1.0", ["imednet>=2.0.0,<3.0.0"])
    manifest_path = repo_dir / ".release-please-manifest.json"
    manifest_path.write_text(
        json.dumps({"packages/core": "2.1.0", "packages/plugins-tui": "1.1.0"}),
        encoding="utf-8",
    )
    subprocess.run([git_bin, "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        [git_bin, "commit", "-m", "chore: release 2.1.0"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run([git_bin, "tag", "imednet-v2.1.0"], cwd=repo_dir, check=True)

    _write_pkg("core", "imednet", "imednet", "2.2.0", [])
    manifest_path.write_text(
        json.dumps({"packages/core": "2.2.0", "packages/plugins-tui": "1.1.0"}),
        encoding="utf-8",
    )
    subprocess.run([git_bin, "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        [git_bin, "commit", "-m", "chore: release 2.2.0"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run([git_bin, "tag", "imednet-v2.2.0"], cwd=repo_dir, check=True)
    subprocess.run([git_bin, "tag", "imednet-tui-v1.1.0"], cwd=repo_dir, check=True)

    # 1. Patch bump of core (2.2.0 -> 2.2.1) without plugin bump succeeds without querying PyPI
    _write_pkg("core", "imednet", "imednet", "2.2.1", [])
    manifest_path.write_text(
        json.dumps({"packages/core": "2.2.1", "packages/plugins-tui": "1.1.0"}),
        encoding="utf-8",
    )
    patch_dist = tmp_path / "patch_dist"
    patch_dist.mkdir()
    vpc._build_single_wheel(uv_bin, core_dir, patch_dist)
    patch_core_whl = next(patch_dist.glob("imednet-*.whl"))
    patch_queries: list[str] = []
    vpc.verify_published_plugin_tags_against_core(
        patch_core_whl,
        repo_root=repo_dir,
        manifest_path=manifest_path,
        packages_dir=repo_dir / "packages",
        uv_lock_path=tmp_path / "none.lock",
        pypi_status_checker=lambda url: (patch_queries.append(url), 200)[1],
    )
    assert patch_queries == []

    # 2. Minor bump of core (2.2.0 -> 2.3.0) with major-bounded published (HTTP 200) plugin tag succeeds
    _write_pkg("core", "imednet", "imednet", "2.3.0", [])
    manifest_path.write_text(
        json.dumps({"packages/core": "2.3.0", "packages/plugins-tui": "1.1.0"}),
        encoding="utf-8",
    )
    minor_dist = tmp_path / "minor_dist"
    minor_dist.mkdir()
    vpc._build_single_wheel(uv_bin, core_dir, minor_dist)
    assert any(minor_dist.glob("imednet-*.whl"))
    published_queries: list[str] = []
    vpc.verify_release_distribution(
        minor_dist,
        package="core",
        releasing_packages=["core"],
        repo_root=repo_dir,
        packages_dir=repo_dir / "packages",
        manifest_path=manifest_path,
        uv_lock_path=tmp_path / "none.lock",
        pypi_status_checker=lambda url: (published_queries.append(url), 200)[1],
    )
    assert published_queries == ["https://pypi.org/pypi/imednet-tui/1.1.0/json"]

    # 3. Minor bump of core (2.2.0 -> 2.3.0) still fails if an imednet.spi symbol is removed
    _write_pkg("core", "imednet", "imednet", "2.3.0", [], spi_body="# SpiToken removed\n")
    broken_spi_dist = tmp_path / "broken_spi_dist"
    broken_spi_dist.mkdir()
    vpc._build_single_wheel(uv_bin, core_dir, broken_spi_dist)
    with pytest.raises(
        vpc.ConsumptionValidationError,
        match="Published plugin tag 'imednet-tui-v1.1.0' fails imednet.spi compatibility against HEAD imednet==2.3.0",
    ):
        vpc.verify_release_distribution(
            broken_spi_dist,
            package="core",
            releasing_packages=["core"],
            repo_root=repo_dir,
            packages_dir=repo_dir / "packages",
            manifest_path=manifest_path,
            uv_lock_path=tmp_path / "none.lock",
            pypi_status_checker=lambda _url: 200,
        )

    # 4. Major bump of core (2.2.0 -> 3.0.0) while published (HTTP 200) plugin stays on <3.0.0 fails
    _write_pkg("core", "imednet", "imednet", "3.0.0", [])
    manifest_path.write_text(
        json.dumps({"packages/core": "3.0.0", "packages/plugins-tui": "1.1.0"}),
        encoding="utf-8",
    )
    major_dist = tmp_path / "major_dist"
    major_dist.mkdir()
    vpc._build_single_wheel(uv_bin, core_dir, major_dist)
    with pytest.raises(
        vpc.ConsumptionValidationError,
        match="Published plugin tag 'imednet-tui-v1.1.0'.*cannot install cleanly against HEAD imednet==3.0.0",
    ):
        vpc.verify_release_distribution(
            major_dist,
            package="core",
            releasing_packages=["core"],
            repo_root=repo_dir,
            packages_dir=repo_dir / "packages",
            manifest_path=manifest_path,
            uv_lock_path=tmp_path / "none.lock",
            pypi_status_checker=lambda _url: 200,
        )

    # 5. Bumping plugins-tui to 2.0.0 alongside major core 3.0.0 resolves the conflict without PyPI calls
    _write_pkg("plugins-tui", "imednet-tui", "imednet_tui", "2.0.0", ["imednet>=3.0.0,<4.0.0"])
    manifest_path.write_text(
        json.dumps({"packages/core": "3.0.0", "packages/plugins-tui": "2.0.0"}),
        encoding="utf-8",
    )
    co_bumped_queries: list[str] = []
    vpc.verify_release_distribution(
        major_dist,
        package="core",
        releasing_packages=["core", "plugins-tui"],
        repo_root=repo_dir,
        packages_dir=repo_dir / "packages",
        manifest_path=manifest_path,
        uv_lock_path=tmp_path / "none.lock",
        pypi_status_checker=lambda url: (co_bumped_queries.append(url), 200)[1],
    )
    assert co_bumped_queries == []


def test_verify_published_plugin_tags_does_not_mask_legacy_single_minor_tag(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Published legacy <2.3.0 tags fail, unpublished 404 tags still check SPI, and errors fail closed."""
    git_bin = vpc.shutil.which("git")
    uv_bin = vpc.shutil.which("uv")
    assert git_bin is not None and uv_bin is not None

    repo_dir = tmp_path / "legacy_repo"
    repo_dir.mkdir()
    subprocess.run([git_bin, "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        [git_bin, "config", "user.email", "test@example.com"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [git_bin, "config", "user.name", "Test"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )

    def _write_pkg(
        folder: str,
        dist_name: str,
        import_pkg: str,
        ver: str,
        deps: list[str],
        *,
        spi_body: str = "class SpiToken:\n    pass\n",
    ) -> Path:
        pkg_dir = repo_dir / "packages" / folder
        src_pkg = pkg_dir / "src" / import_pkg
        src_pkg.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "README.md").write_text(f"# {dist_name}\n", encoding="utf-8")
        (src_pkg / "py.typed").write_text("", encoding="utf-8")
        if dist_name == "imednet":
            spi_dir = src_pkg / "spi"
            spi_dir.mkdir(exist_ok=True)
            (src_pkg / "__init__.py").write_text(f'__version__ = "{ver}"\n', encoding="utf-8")
            (spi_dir / "__init__.py").write_text(spi_body, encoding="utf-8")
        else:
            (src_pkg / "__init__.py").write_text(
                "from imednet.spi import SpiToken\nTOKEN = SpiToken\n", encoding="utf-8"
            )
        (pkg_dir / "pyproject.toml").write_text(
            "[build-system]\n"
            'requires = ["hatchling"]\n'
            'build-backend = "hatchling.build"\n\n'
            "[project]\n"
            f'name = "{dist_name}"\n'
            f'version = "{ver}"\n'
            'readme = "README.md"\n'
            'license = "MIT"\n'
            'requires-python = ">=3.12,<3.15"\n'
            f"dependencies = {json.dumps(deps)}\n\n"
            "[tool.hatch.build.targets.wheel]\n"
            f'packages = ["src/{import_pkg}"]\n',
            encoding="utf-8",
        )
        return pkg_dir

    # Commit a legacy scripts/tighten_dependencies.py that emits single-minor <2.3.0 bounds
    legacy_script_src = (vpc.ROOT / "scripts" / "tighten_dependencies.py").read_text(
        encoding="utf-8"
    )
    legacy_script_src = legacy_script_src.replace(
        '    if major == 0:\n        return f"<0.{minor + 1}.0"\n    return f"<{major + 1}.0.0"',
        '    return f"<{major}.{minor + 1}.0"',
    )
    legacy_script = repo_dir / "scripts" / "tighten_dependencies.py"
    legacy_script.parent.mkdir(parents=True, exist_ok=True)
    legacy_script.write_text(legacy_script_src, encoding="utf-8")

    core_dir = _write_pkg("core", "imednet", "imednet", "2.2.0", [])
    _write_pkg("plugins-tui", "imednet-tui", "imednet_tui", "1.2.0", ["imednet>=2.0.0,<3.0.0"])
    manifest_path = repo_dir / ".release-please-manifest.json"
    manifest_path.write_text(
        json.dumps({"packages/core": "2.2.0", "packages/plugins-tui": "1.2.0"}),
        encoding="utf-8",
    )
    subprocess.run([git_bin, "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        [git_bin, "commit", "-m", "chore: release 2.2.0"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run([git_bin, "tag", "imednet-v2.2.0"], cwd=repo_dir, check=True)
    subprocess.run([git_bin, "tag", "imednet-tui-v1.2.0"], cwd=repo_dir, check=True)

    # Minor core bump (2.2.0 -> 2.3.0)
    _write_pkg("core", "imednet", "imednet", "2.3.0", [])
    manifest_path.write_text(
        json.dumps({"packages/core": "2.3.0", "packages/plugins-tui": "1.2.0"}),
        encoding="utf-8",
    )
    minor_dist = tmp_path / "legacy_minor_dist"
    minor_dist.mkdir()
    vpc._build_single_wheel(uv_bin, core_dir, minor_dist)

    # 1. PyPI HTTP 200: must still reject the legacy <2.3.0 tag via historical wheel install
    with pytest.raises(
        vpc.ConsumptionValidationError,
        match="Published plugin tag 'imednet-tui-v1.2.0'.*cannot install cleanly against HEAD imednet==2.3.0",
    ):
        vpc.verify_release_distribution(
            minor_dist,
            package="core",
            releasing_packages=["core"],
            repo_root=repo_dir,
            packages_dir=repo_dir / "packages",
            manifest_path=manifest_path,
            uv_lock_path=tmp_path / "none.lock",
            pypi_status_checker=lambda _url: 200,
        )

    # 2. PyPI HTTP 404: skips historical wheel install with explicit warning when SPI is compatible
    capsys.readouterr()
    vpc.verify_release_distribution(
        minor_dist,
        package="core",
        releasing_packages=["core"],
        repo_root=repo_dir,
        packages_dir=repo_dir / "packages",
        manifest_path=manifest_path,
        uv_lock_path=tmp_path / "none.lock",
        pypi_status_checker=lambda _url: 404,
    )
    captured = capsys.readouterr()
    assert "WARNING:" in captured.err
    assert "imednet-tui-v1.2.0" in captured.err
    assert "HTTP 404" in captured.err
    assert "skipping historical wheel installation" in captured.err

    # 3. PyPI HTTP 404 + broken imednet.spi symbol: must still fail SPI compatibility check
    _write_pkg("core", "imednet", "imednet", "2.3.0", [], spi_body="# SpiToken removed\n")
    broken_spi_dist = tmp_path / "legacy_broken_spi_dist"
    broken_spi_dist.mkdir()
    vpc._build_single_wheel(uv_bin, core_dir, broken_spi_dist)
    with pytest.raises(
        vpc.ConsumptionValidationError,
        match="Unpublished plugin tag 'imednet-tui-v1.2.0' fails imednet.spi compatibility against HEAD imednet==2.3.0",
    ):
        vpc.verify_release_distribution(
            broken_spi_dist,
            package="core",
            releasing_packages=["core"],
            repo_root=repo_dir,
            packages_dir=repo_dir / "packages",
            manifest_path=manifest_path,
            uv_lock_path=tmp_path / "none.lock",
            pypi_status_checker=lambda _url: 404,
        )

    # 4. PyPI HTTP 503: fails closed
    with pytest.raises(
        vpc.ConsumptionValidationError,
        match="Unexpected HTTP status 503 from PyPI metadata endpoint",
    ):
        vpc.verify_release_distribution(
            minor_dist,
            package="core",
            releasing_packages=["core"],
            repo_root=repo_dir,
            packages_dir=repo_dir / "packages",
            manifest_path=manifest_path,
            uv_lock_path=tmp_path / "none.lock",
            pypi_status_checker=lambda _url: 503,
        )

    # 5. Network error (URLError): fails closed
    def _raise_network_error(_url: str) -> int:
        raise urllib.error.URLError("DNS resolution failed")

    with pytest.raises(
        vpc.ConsumptionValidationError,
        match="Failed to verify PyPI publication status.*DNS resolution failed",
    ):
        vpc.verify_release_distribution(
            minor_dist,
            package="core",
            releasing_packages=["core"],
            repo_root=repo_dir,
            packages_dir=repo_dir / "packages",
            manifest_path=manifest_path,
            uv_lock_path=tmp_path / "none.lock",
            pypi_status_checker=_raise_network_error,
        )

    # 6. End-to-end offline HTTP server via PYPI_BASE_URL and --pypi-base-url
    recorded_requests: list[tuple[str, str | None]] = []
    response_code = {"status": 404}

    class _PyPIHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            recorded_requests.append((self.path, self.headers.get("User-Agent")))
            self.send_response(response_code["status"])
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _PyPIHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        parsed_args = vpc.parse_args(["--pypi-base-url", base_url])
        assert parsed_args.pypi_base_url == base_url

        # Uses PYPI_BASE_URL env var when pypi_base_url argument is omitted
        monkeypatch.setenv("PYPI_BASE_URL", base_url)
        vpc.verify_release_distribution(
            minor_dist,
            package="core",
            releasing_packages=["core"],
            repo_root=repo_dir,
            packages_dir=repo_dir / "packages",
            manifest_path=manifest_path,
            uv_lock_path=tmp_path / "none.lock",
        )
        assert recorded_requests == [
            ("/pypi/imednet-tui/1.2.0/json", vpc.pypi_release_preflight.USER_AGENT)
        ]

        # HTTP 500 from local server fails closed
        response_code["status"] = 500
        with pytest.raises(
            vpc.ConsumptionValidationError,
            match="Unexpected HTTP status 500 from PyPI metadata endpoint",
        ):
            vpc.verify_release_distribution(
                minor_dist,
                package="core",
                releasing_packages=["core"],
                repo_root=repo_dir,
                packages_dir=repo_dir / "packages",
                manifest_path=manifest_path,
                uv_lock_path=tmp_path / "none.lock",
                pypi_base_url=base_url,
            )

        # Invalid URL scheme fails closed via shared scheme validation
        with pytest.raises(
            vpc.ConsumptionValidationError,
            match="PyPI metadata URL must be an http\\(s\\) URL",
        ):
            vpc.verify_release_distribution(
                minor_dist,
                package="core",
                releasing_packages=["core"],
                repo_root=repo_dir,
                packages_dir=repo_dir / "packages",
                manifest_path=manifest_path,
                uv_lock_path=tmp_path / "none.lock",
                pypi_base_url="file:///etc/passwd",
            )
    finally:
        server.shutdown()
        server.server_close()


def test_build_helpers_and_clean_room_rebuild_pass_build_constraints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert vpc.BUILD_CONSTRAINTS_PATH == vpc.ROOT / "build-constraints.txt"
    assert vpc.BUILD_CONSTRAINTS_PATH.is_file()

    custom_constraints = tmp_path / "custom-build-constraints.txt"
    custom_constraints.write_text("hatchling==1.33.0\n", encoding="utf-8")
    pkg_dir = tmp_path / "packages" / "sample"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "pyproject.toml").write_text(
        '[project]\nname = "imednet-sample"\nversion = "1.0.0"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/imednet_sample"]\n',
        encoding="utf-8",
    )
    out_dir = tmp_path / "dist"
    out_dir.mkdir()

    recorded_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(vpc, "run", fake_run)

    vpc._build_single_wheel("uv", pkg_dir, out_dir, build_constraints_path=custom_constraints)
    vpc._build_single_sdist("uv", pkg_dir, out_dir, build_constraints_path=custom_constraints)

    expected_flags = [
        "--build-constraints",
        str(custom_constraints.resolve()),
        "--require-build-hashes",
        "--preview-features",
        "build-dependency-hashes",
    ]
    assert len(recorded_cmds) == 2
    for cmd in recorded_cmds:
        assert cmd[:2] == ["uv", "build"]
        idx = cmd.index("--build-constraints")
        assert cmd[idx : idx + len(expected_flags)] == expected_flags

    # Clean-room rebuild also forwards --build-constraints and hash enforcement flags
    sdist_dir = tmp_path / "sdists"
    sdist_dir.mkdir()
    sdist_path = sdist_dir / "imednet_sample-1.0.0.tar.gz"
    _write_typed_sdist(sdist_path, dist_name="imednet-sample", import_pkg="imednet_sample")

    rebuild_cmds: list[list[str]] = []

    def fake_rebuild_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        rebuild_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(vpc, "run", fake_rebuild_run)
    monkeypatch.setattr(vpc, "verify_wheel_metadata", lambda *_a, **_kw: None)
    monkeypatch.setattr(vpc, "verify_wheel_py_typed", lambda *_a, **_kw: None)
    monkeypatch.setattr(vpc, "verify_wheel_mypy_strict", lambda *_a, **_kw: None)

    vpc.verify_sdist_clean_room_rebuilds(
        sdist_dir,
        packages_dir=tmp_path / "packages",
        uv_lock_path=tmp_path / "nonexistent.lock",
        build_constraints_path=custom_constraints,
    )
    assert len(rebuild_cmds) == 1
    rebuild_idx = rebuild_cmds[0].index("--build-constraints")
    assert rebuild_cmds[0][rebuild_idx : rebuild_idx + len(expected_flags)] == expected_flags


def test_install_into_venv_fails_closed_when_locked_installs_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    python_bin = tmp_path / "venv" / "bin" / "python"
    dist_dir = tmp_path / "dist"
    constraints_file = tmp_path / "constraints.txt"
    locked_file = tmp_path / "locked-constraints.txt"
    specs = ["imednet"]

    # 1. Locked constraints present + both offline and online locked installs fail -> fail closed
    failed_cmds: list[list[str]] = []

    def always_fail(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        failed_cmds.append(list(cmd))
        raise subprocess.CalledProcessError(1, cmd, output="", stderr="resolution conflict")

    monkeypatch.setattr(vpc, "run", always_fail)

    with pytest.raises(subprocess.CalledProcessError):
        vpc._install_into_venv(
            "uv",
            python_bin,
            dist_dir,
            constraints_file,
            locked_file,
            specs,
            str(tmp_path),
        )

    assert len(failed_cmds) == 2
    assert all(str(locked_file) in cmd for cmd in failed_cmds)
    assert "--offline" in failed_cmds[0]
    assert "--offline" not in failed_cmds[1]

    # 2. Explicit opt-in allows unlocked fallback after locked installs fail
    fallback_cmds: list[list[str]] = []

    def fail_locked_only(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        fallback_cmds.append(list(cmd))
        if str(locked_file) in cmd:
            raise subprocess.CalledProcessError(1, cmd, output="", stderr="locked conflict")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(vpc, "run", fail_locked_only)

    vpc._install_into_venv(
        "uv",
        python_bin,
        dist_dir,
        constraints_file,
        locked_file,
        specs,
        str(tmp_path),
        allow_unlocked_fallback=True,
    )
    assert len(fallback_cmds) == 3
    assert str(locked_file) in fallback_cmds[0]
    assert str(locked_file) in fallback_cmds[1]
    assert str(locked_file) not in fallback_cmds[2]

    # 3. When locked_constraints_file is None, unlocked_cmd runs directly
    unlocked_cmds: list[list[str]] = []

    def succeed_unlocked(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        unlocked_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(vpc, "run", succeed_unlocked)

    vpc._install_into_venv(
        "uv",
        python_bin,
        dist_dir,
        constraints_file,
        None,
        specs,
        str(tmp_path),
    )
    assert len(unlocked_cmds) == 1
    assert "--offline" in unlocked_cmds[0]
    assert str(locked_file) not in unlocked_cmds[0]
