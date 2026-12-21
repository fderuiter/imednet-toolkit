import email
import json
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parent.parent.parent / "scripts"))
import tighten_dependencies as td

ROOT = Path(__file__).resolve().parents[2]


def _build_test_wheel(
    wheel_path: Path,
    *,
    name: str,
    version: str = "1.1.0",
    requires_dist: list[str] | None = None,
) -> Path:
    norm = name.replace("-", "_")
    dist_info = f"{norm}-{version}.dist-info"
    req_headers = "".join(f"Requires-Dist: {req}\n" for req in (requires_dist or []))
    metadata = f"Metadata-Version: 2.4\nName: {name}\nVersion: {version}\n{req_headers}\n# {name}\n"
    with zipfile.ZipFile(wheel_path, "w") as zf:
        zf.writestr(f"{dist_info}/METADATA", metadata)
        zf.writestr(
            f"{dist_info}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        zf.writestr(f"{dist_info}/RECORD", "")
        zf.writestr(f"{norm}/__init__.py", "")
    return wheel_path


def test_compute_upper_bound():
    assert td.compute_upper_bound("0.8.0") == "<0.9.0"
    assert td.compute_upper_bound("1.1.0") == "<2.0.0"
    assert td.compute_upper_bound("1.2.3") == "<2.0.0"
    assert td.compute_upper_bound("2.0.0") == "<3.0.0"
    assert td.compute_upper_bound("2.2.0") == "<3.0.0"


def test_rewrite_spec():
    assert td.rewrite_spec(">=0.8.0,<1.0.0", "0.8.0") == ">=0.8.0,<0.9.0"
    assert td.rewrite_spec(">=1.0.0,<2.0.0", "1.1.0") == ">=1.1.0,<2.0.0"
    assert td.rewrite_spec(">=2.0.0,<3.0.0", "2.2.0") == ">=2.2.0,<3.0.0"
    assert td.rewrite_spec(">=0.5", "0.6.0") == ">=0.6.0,<0.7.0"
    assert td.rewrite_spec("~=1.0.0", "1.1.0") == ">=1.1.0,<2.0.0"
    assert td.rewrite_spec("==1.0.0", "1.1.0") == ">=1.1.0,<2.0.0"
    assert td.rewrite_spec("", "0.8.0") == ">=0.8.0,<0.9.0"
    assert td.rewrite_spec("   ", "1.1.0") == ">=1.1.0,<2.0.0"
    assert td.rewrite_spec(">=0.8.0,!=0.8.1,<1.0.0", "0.8.0") == ">=0.8.0,!=0.8.1,<0.9.0"
    assert (
        td.rewrite_spec(">=1.0.0, !=1.1.1, !=1.1.2, <2.0.0", "1.1.0")
        == ">=1.1.0,!=1.1.1,!=1.1.2,<2.0.0"
    )


def test_process_dependency():
    internal_pkgs = {"imednet": {"version": "0.8.0"}, "imednet-workflows": {"version": "0.6.0"}}
    assert td.process_dependency("imednet", internal_pkgs) == "imednet>=0.8.0,<0.9.0"
    assert (
        td.process_dependency("imednet[cli]>=0.5.0,<1.0.0", internal_pkgs)
        == "imednet[cli]>=0.8.0,<0.9.0"
    )
    assert (
        td.process_dependency("imednet[cli]>=0.5.0,!=0.8.1,<2.0.0; extra == 'cli'", internal_pkgs)
        == "imednet[cli]>=0.8.0,!=0.8.1,<0.9.0; extra == 'cli'"
    )
    assert (
        td.process_dependency("imednet (>=0.5.0, <2.0.0)", internal_pkgs) == "imednet>=0.8.0,<0.9.0"
    )
    # Should not touch non-internal
    assert td.process_dependency("pandas>=1.0", internal_pkgs) == "pandas>=1.0"
    # Should not match prefix
    assert td.process_dependency("imednet-sinks", internal_pkgs) == "imednet-sinks"
    # Should replace stale >= lower bounds on hyphenated internal packages
    assert (
        td.process_dependency("imednet-workflows>=0.5", internal_pkgs)
        == "imednet-workflows>=0.6.0,<0.7.0"
    )


def test_tighten_file(tmp_path):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text("""[project]
name = "imednet"
keywords = ["imednet", "imednet-workflows", "sdk"]
dependencies = [
    "imednet>=0.5.0,<2.0.0",
    "imednet-workflows>=0.5.0,<2.0.0",
    "pandas>=2.0.0,<3.0.0"
]
[project.optional-dependencies]
cli = ["imednet-workflows[cli]"]
bare = ["imednet-workflows"]
""")

    internal_pkgs = {
        "imednet": {"version": "0.8.0", "pyproject_path": pyproject},
        "imednet-workflows": {"version": "0.8.0", "pyproject_path": pyproject},
    }

    assert td.tighten_file(pyproject, internal_pkgs) is True

    content = pyproject.read_text()
    assert 'name = "imednet"' in content
    assert 'keywords = ["imednet", "imednet-workflows", "sdk"]' in content
    assert "imednet>=0.8.0,<0.9.0" in content
    assert "imednet-workflows>=0.8.0,<0.9.0" in content
    assert "imednet-workflows[cli]>=0.8.0,<0.9.0" in content
    assert 'bare = ["imednet-workflows>=0.8.0,<0.9.0"]' in content
    assert "pandas>=2.0.0,<3.0.0" in content

    # Backup should exist
    backup = tmp_path / "pyproject.toml.bak"
    assert backup.exists()


def test_restore_files(tmp_path):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text("modified")
    backup = tmp_path / "pyproject.toml.bak"
    backup.write_text("original")

    internal_pkgs = {"imednet": {"version": "0.8.0", "pyproject_path": pyproject}}

    td.restore_files(internal_pkgs)

    assert pyproject.read_text() == "original"
    assert not backup.exists()


def test_rewrite_real_workspace_manifests_and_restore(tmp_path: Path) -> None:
    """Verify --rewrite tightens plugins-workflows, plugins-sinks, plugins-tui, and providers-airflow and --restore cleans up."""
    manifest_versions = {
        "packages/core": "1.1.0",
        "packages/plugins-workflows": "1.1.0",
        "packages/providers-airflow": "1.1.0",
        "packages/plugins-sinks": "1.0.1",
        "packages/plugins-tui": "1.0.0",
    }
    originals: dict[str, str] = {}
    copied_tomls: dict[str, Path] = {}
    for folder in manifest_versions:
        src_toml = ROOT / folder / "pyproject.toml"
        dst_toml = tmp_path / folder / "pyproject.toml"
        dst_toml.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_toml, dst_toml)
        originals[folder] = dst_toml.read_text(encoding="utf-8")
        copied_tomls[folder] = dst_toml

    manifest_path = tmp_path / ".release-please-manifest.json"
    manifest_path.write_text(json.dumps(manifest_versions), encoding="utf-8")

    td.main(["--rewrite", "--manifest", str(manifest_path)])

    for ext_folder in (
        "packages/plugins-workflows",
        "packages/plugins-sinks",
        "packages/plugins-tui",
        "packages/providers-airflow",
    ):
        parsed = tomllib.loads(copied_tomls[ext_folder].read_text(encoding="utf-8"))
        orig_parsed = tomllib.loads(originals[ext_folder])
        assert parsed["project"]["version"] == orig_parsed["project"]["version"]
        assert "imednet>=1.1.0,<2.0.0" in parsed["project"]["dependencies"]
        assert "imednet>=1.0.0,<2.0.0" not in parsed["project"]["dependencies"]

    # External dependencies must remain completely untouched
    wf_deps = tomllib.loads(copied_tomls["packages/plugins-workflows"].read_text("utf-8"))[
        "project"
    ]["dependencies"]
    orig_wf_external = [
        d
        for d in tomllib.loads(originals["packages/plugins-workflows"])["project"]["dependencies"]
        if not d.startswith("imednet")
    ]
    assert [d for d in wf_deps if not d.startswith("imednet")] == orig_wf_external
    assert any(dep.startswith("pandas>=") for dep in wf_deps)

    tui_deps = tomllib.loads(copied_tomls["packages/plugins-tui"].read_text("utf-8"))["project"][
        "dependencies"
    ]
    assert any(dep.startswith("textual>=") for dep in tui_deps)

    airflow_proj = tomllib.loads(copied_tomls["packages/providers-airflow"].read_text("utf-8"))[
        "project"
    ]
    orig_airflow_external = [
        d
        for d in tomllib.loads(originals["packages/providers-airflow"])["project"]["dependencies"]
        if not d.startswith("imednet")
    ]
    assert [d for d in airflow_proj["dependencies"] if not d.startswith("imednet")] == (
        orig_airflow_external
    )
    assert any(dep.startswith("apache-airflow>=") for dep in airflow_proj["dependencies"])
    assert "imednet-workflows>=1.1.0,<2.0.0" in airflow_proj["dependencies"]
    for extra_name in ("export", "workflows", "all"):
        assert (
            "imednet-workflows>=1.1.0,<2.0.0" in airflow_proj["optional-dependencies"][extra_name]
        )
        assert "imednet-workflows" not in airflow_proj["optional-dependencies"][extra_name]
    for extra_name in ("mongodb", "neo4j", "sinks", "snowflake", "all"):
        assert (
            "imednet-plugins-sinks>=1.0.1,<2.0.0"
            in airflow_proj["optional-dependencies"][extra_name]
        )

    core_proj = tomllib.loads(copied_tomls["packages/core"].read_text("utf-8"))["project"]
    assert core_proj["name"] == "imednet"
    assert "imednet-tui>=1.0.0,<2.0.0" in core_proj["optional-dependencies"]["tui"]

    # --restore returns every manifest to its exact original contents and deletes backups
    td.main(["--restore", "--manifest", str(manifest_path)])
    for folder, dst_toml in copied_tomls.items():
        assert dst_toml.read_text(encoding="utf-8") == originals[folder]
        assert not dst_toml.with_suffix(".toml.bak").exists()


def test_rewrite_real_workspace_manifests_2x_major_bounds(tmp_path: Path) -> None:
    """Verify --rewrite emits SemVer major upper bounds for 2.x/1.x workspace manifests."""
    manifest_versions = {
        "packages/core": "2.2.0",
        "packages/plugins-workflows": "2.2.0",
        "packages/providers-airflow": "2.2.0",
        "packages/plugins-sinks": "2.1.0",
        "packages/plugins-tui": "1.2.0",
    }
    copied_tomls: dict[str, Path] = {}
    for folder in manifest_versions:
        src_toml = ROOT / folder / "pyproject.toml"
        dst_toml = tmp_path / folder / "pyproject.toml"
        dst_toml.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_toml, dst_toml)
        copied_tomls[folder] = dst_toml

    manifest_path = tmp_path / ".release-please-manifest.json"
    manifest_path.write_text(json.dumps(manifest_versions), encoding="utf-8")

    td.main(["--rewrite", "--manifest", str(manifest_path)])

    for ext_folder in (
        "packages/plugins-workflows",
        "packages/plugins-sinks",
        "packages/plugins-tui",
        "packages/providers-airflow",
    ):
        parsed = tomllib.loads(copied_tomls[ext_folder].read_text(encoding="utf-8"))
        assert "imednet>=2.2.0,<3.0.0" in parsed["project"]["dependencies"]

    core_proj = tomllib.loads(copied_tomls["packages/core"].read_text(encoding="utf-8"))["project"]
    for sink_extra in ("mongodb", "neo4j", "snowflake"):
        assert (
            "imednet-plugins-sinks>=2.1.0,<3.0.0" in core_proj["optional-dependencies"][sink_extra]
        )
    assert "imednet-workflows>=2.2.0,<3.0.0" in core_proj["optional-dependencies"]["export"]
    assert "imednet-tui>=1.2.0,<2.0.0" in core_proj["optional-dependencies"]["tui"]


def test_providers_airflow_built_wheel_emits_matching_imednet_workflows_bounds(
    tmp_path: Path,
) -> None:
    """Building apache-airflow-providers-imednet produces identical imednet-workflows bounds across base and extras."""
    uv_bin = shutil.which("uv")
    assert uv_bin is not None

    manifest_versions = json.loads((ROOT / ".release-please-manifest.json").read_text("utf-8"))
    for folder in manifest_versions:
        src_dir = ROOT / folder
        dst_dir = tmp_path / folder
        shutil.copytree(src_dir, dst_dir, ignore=shutil.ignore_patterns("dist", "*.egg-info"))

    manifest_path = tmp_path / ".release-please-manifest.json"
    manifest_path.write_text(json.dumps(manifest_versions), encoding="utf-8")

    td.main(["--rewrite", "--manifest", str(manifest_path)])
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    build_cmd = [
        uv_bin,
        "build",
        "--wheel",
        "--no-create-gitignore",
        "--out-dir",
        str(dist_dir),
        str(tmp_path / "packages" / "providers-airflow"),
    ]
    proc = subprocess.run([*build_cmd, "--offline"], capture_output=True, text=True)
    if proc.returncode != 0:
        subprocess.run(build_cmd, check=True, capture_output=True, text=True)

    td.main(["--verify-wheels", str(dist_dir), "--manifest", str(manifest_path)])

    wheels = list(dist_dir.glob("apache_airflow_providers_imednet-*.whl"))
    assert len(wheels) == 1
    with zipfile.ZipFile(wheels[0]) as zf:
        meta_name = next(n for n in zf.namelist() if n.endswith(".dist-info/METADATA"))
        msg = email.message_from_bytes(zf.read(meta_name))

    wf_entries = [
        req
        for req in (msg.get_all("Requires-Dist", []) or [])
        if td.parse_requires_dist_entry(req)[0] == "imednet-workflows"
    ]
    assert len(wf_entries) == 4  # base + export + workflows + all
    parsed_clauses = {frozenset(td.parse_requires_dist_entry(req)[1]) for req in wf_entries}
    expected_ver = manifest_versions["packages/plugins-workflows"]
    assert parsed_clauses == {
        frozenset({f">={expected_ver}", td.compute_upper_bound(expected_ver)})
    }


def test_verify_wheels_rejects_stale_unconstrained_and_conflicting_bounds(tmp_path: Path) -> None:
    internal_pkgs = {
        "imednet": {"version": "1.1.0"},
        "imednet-workflows": {"version": "1.1.0"},
    }
    manifest_dir = tmp_path / "workspace"
    for folder, name, ver in (
        ("packages/core", "imednet", "1.1.0"),
        ("packages/plugins-workflows", "imednet-workflows", "1.1.0"),
    ):
        p = manifest_dir / folder / "pyproject.toml"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f'[project]\nname = "{name}"\nversion = "{ver}"\n', encoding="utf-8")
    manifest_path = manifest_dir / ".release-please-manifest.json"
    manifest_path.write_text(
        json.dumps({"packages/core": "1.1.0", "packages/plugins-workflows": "1.1.0"}),
        encoding="utf-8",
    )

    valid_dir = tmp_path / "valid"
    valid_dir.mkdir()
    _build_test_wheel(
        valid_dir / "apache_airflow_providers_imednet-1.1.0-py3-none-any.whl",
        name="apache-airflow-providers-imednet",
        requires_dist=[
            "apache-airflow>=2.7.0",
            "imednet<2.0.0,>=1.1.0",
            "imednet-workflows!=1.1.1,<2.0.0,>=1.1.0",
            "imednet-workflows!=1.1.1,>=1.1.0,<2.0.0 ; extra == 'export'",
        ],
    )
    td.verify_wheels([valid_dir], internal_pkgs, base_dir=manifest_dir)
    td.main(["--verify-wheels", str(valid_dir), "--manifest", str(manifest_path)])

    bad_cases = [
        ("stale_lower", ["imednet>=1.0.0,<2.0.0"], "stale or mismatched internal bounds"),
        ("stale_upper", ["imednet>=1.1.0,<1.2.0"], "stale or mismatched internal bounds"),
        ("overshot_upper", ["imednet>=1.1.0,<3.0.0"], "stale or mismatched internal bounds"),
        (
            "unconstrained_extra",
            ["imednet>=1.1.0,<2.0.0", "imednet-workflows ; extra == 'export'"],
            "unconstrained internal Requires-Dist",
        ),
        (
            "conflicting_exclusions",
            [
                "imednet-workflows>=1.1.0,!=1.1.1,<2.0.0",
                "imednet-workflows>=1.1.0,<2.0.0 ; extra == 'export'",
            ],
            "conflicting internal Requires-Dist bounds",
        ),
        (
            "direct_url",
            ["imednet @ file:///tmp/imednet-1.1.0-py3-none-any.whl"],
            "direct URL internal dependency",
        ),
    ]
    for case_name, reqs, expected_msg in bad_cases:
        case_dir = tmp_path / case_name
        case_dir.mkdir()
        whl = _build_test_wheel(
            case_dir / "sample_ext-1.0.0-py3-none-any.whl",
            name="sample-ext",
            requires_dist=reqs,
        )
        with pytest.raises(ValueError, match=expected_msg):
            td.verify_wheels([whl], internal_pkgs, base_dir=manifest_dir)
        with pytest.raises(SystemExit) as exc_info:
            td.main(["--verify-wheels", str(case_dir), "--manifest", str(manifest_path)])
        assert exc_info.value.code == 1
