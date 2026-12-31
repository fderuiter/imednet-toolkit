"""Exercise interpreter compatibility and vulnerable dependency exclusion."""

import json
import os
import shutil
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import httpx
import pytest
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.version import Version
from scripts import audit_dependencies

ROOT = Path(__file__).resolve().parents[2]
_DUMMY_SHA256 = "0" * 64
_SAMPLE_BUILD_CONSTRAINTS = f"hatchling==1.33.0 \\\n    --hash=sha256:{_DUMMY_SHA256}\n"
_SAMPLE_BUILD_AUDIT_JSON = json.dumps(
    {"dependencies": [{"name": "hatchling", "version": "1.33.0", "vulns": []}], "fixes": []}
)


def test_published_packages_keep_supported_python_lines() -> None:
    """Published packages enforce Python >=3.12,<3.15 (3.12, 3.13, 3.14)."""
    for path in ROOT.glob("packages/*/pyproject.toml"):
        project = tomllib.loads(path.read_text())["project"]
        supported = SpecifierSet(project["requires-python"])
        assert "3.11.99" not in supported, path
        assert "3.15.0" not in supported, path
        for version in ("3.12", "3.13", "3.14"):
            assert version in supported, path


def test_workspace_rejects_python_without_patched_selector_support() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    supported = SpecifierSet(project["requires-python"])
    assert "3.11.99" not in supported
    assert "3.15.0" not in supported
    for version in ("3.12", "3.13", "3.14"):
        assert version in supported


@pytest.mark.parametrize(
    ("name", "affected", "patched", "later_patch"),
    [
        ("soupsieve", ("2.9.2", "2.10", "3.0.4", "4.0.1", "4.1"), "4.1.1", "4.1.2"),
        ("mako", ("1.3.12", "1.4.1"), "1.4.2", "1.4.3"),
        ("opentelemetry-api", ("1.37.0", "1.43.0", "1.45.1"), "1.45.2", "1.45.3"),
        ("apache-airflow-providers-smtp", ("2.0.0", "3.0.1", "3.2.1"), "3.2.2", "3.2.3"),
        ("docutils", ("0.21.2", "0.22.4", "0.23.0"), "0.23.1", "0.23.2"),
    ],
)
def test_workspace_resolution_excludes_reported_vulnerabilities(
    name, affected, patched, later_patch
) -> None:
    """All locked copies and fresh uv resolutions must exclude vulnerable releases."""
    locked = tomllib.loads((ROOT / "uv.lock").read_text())
    versions = [p["version"] for p in locked["package"] if p["name"] == name]
    assert versions
    assert all(Version(version) >= Version(patched) for version in versions)
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    constraints = [
        Requirement(value) for value in project["tool"]["uv"].get("constraint-dependencies", [])
    ]
    constraint = next(requirement for requirement in constraints if requirement.name == name)
    assert all(version not in constraint.specifier for version in affected)
    assert patched in constraint.specifier
    assert later_patch in constraint.specifier


def test_workflow_dependency_and_lockfile_exclude_vulnerable_filelock() -> None:
    """Fresh installs and locked installs must both reject affected releases."""
    project = tomllib.loads((ROOT / "packages/plugins-workflows/pyproject.toml").read_text())
    requirements = [Requirement(value) for value in project["project"]["dependencies"]]
    filelock = next(requirement for requirement in requirements if requirement.name == "filelock")
    for version in ("3.20.3", "4.1.0", "4.2.0", "4.2.1", "4.2.10", "4.2.12"):
        assert version not in filelock.specifier
    assert "4.3.0" in filelock.specifier
    locked = tomllib.loads((ROOT / "uv.lock").read_text())
    versions = [
        package["version"] for package in locked["package"] if package["name"] == "filelock"
    ]
    assert versions
    assert all(Version(version) >= Version("4.3.0") for version in versions)


def test_workspace_filelock_constraint_and_lockfile_exclude_2026_advisories() -> None:
    """Workspace constraints and uv.lock must enforce filelock>=4.3.0 against CVE-2026 advisories."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    constraints = [
        Requirement(value) for value in project["tool"]["uv"].get("constraint-dependencies", [])
    ]
    constraint = next(requirement for requirement in constraints if requirement.name == "filelock")
    for version in ("4.2.1", "4.2.10", "4.2.12"):
        assert version not in constraint.specifier
    assert "4.3.0" in constraint.specifier
    assert "4.3.3" in constraint.specifier

    locked = tomllib.loads((ROOT / "uv.lock").read_text())
    versions = [
        package["version"] for package in locked["package"] if package["name"] == "filelock"
    ]
    assert versions
    assert all(Version(version) >= Version("4.3.0") for version in versions)


def test_duckdb_dependencies_and_lockfile_exclude_crashing_v2_release() -> None:
    """Fresh and locked installs must skip duckdb 2.0.0, whose exit crashes 2.0.1 fixed."""
    root_pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    core_project = tomllib.loads((ROOT / "packages/core/pyproject.toml").read_text())["project"]

    dev_reqs = [Requirement(v) for v in root_pyproject["dependency-groups"]["dev"]]
    duckdb_extra_reqs = [Requirement(v) for v in core_project["optional-dependencies"]["duckdb"]]
    export_extra_reqs = [Requirement(v) for v in core_project["optional-dependencies"]["export"]]

    for reqs in (dev_reqs, duckdb_extra_reqs, export_extra_reqs):
        duckdb_req = next(r for r in reqs if r.name == "duckdb")
        assert "1.5.4" in duckdb_req.specifier
        assert "2.0.0" not in duckdb_req.specifier
        assert "2.0.1" in duckdb_req.specifier
        assert "3.0.0" not in duckdb_req.specifier

    locked = tomllib.loads((ROOT / "uv.lock").read_text())
    versions = [p["version"] for p in locked["package"] if p["name"] == "duckdb"]
    assert versions
    assert all(Version("2.0.1") <= Version(v) < Version("3.0.0") for v in versions)


@pytest.mark.parametrize("proxy", ["socks5://127.0.0.1:1", "socks5h://127.0.0.1:1"])
def test_development_clients_support_socks_proxy_configuration(monkeypatch, proxy) -> None:
    """Construct transports without contacting a proxy or EDC server."""
    monkeypatch.setenv("ALL_PROXY", proxy)
    for name in ("all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    with httpx.Client():
        pass


@pytest.mark.asyncio
async def test_async_development_client_supports_socks_proxy_configuration(monkeypatch) -> None:
    """Async transports must also construct with inherited SOCKS settings."""
    monkeypatch.setenv("ALL_PROXY", "socks5h://127.0.0.1:1")
    monkeypatch.delenv("all_proxy", raising=False)
    async with httpx.AsyncClient():
        pass


def test_collect_locked_external_packages_covers_universal_lock_and_markers() -> None:
    """Every external package in uv.lock, including marker-gated entries, must be collected."""
    locked = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    raw_external = {
        (audit_dependencies.normalize_package_name(pkg["name"]), pkg["version"])
        for pkg in locked["package"]
        if not any(
            key in pkg.get("source", {}) for key in ("editable", "virtual", "directory", "path")
        )
    }
    collected = audit_dependencies.collect_locked_external_packages(ROOT / "uv.lock")
    assert collected == raw_external
    assert len(collected) >= 216

    collected_names = {name for name, _ in collected}
    for marker_gated in ("atheris", "pyyaml-ft", "colorama", "httpx2-jsfetch"):
        assert marker_gated in collected_names

    for workspace_member in (
        "imednet",
        "imednet-workflows",
        "apache-airflow-providers-imednet",
        "imednet-plugins-sinks",
        "imednet-tui",
        "imednet-workspace",
    ):
        assert workspace_member not in collected_names


@pytest.mark.parametrize(
    ("vulnerable_pkg", "expected_marker_fragment"),
    [
        ("atheris", "sys_platform != 'win32'"),
        ("colorama", "win32"),
    ],
)
def test_audit_dependencies_fails_on_vulnerable_marker_gated_entries_on_py311_linux(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    vulnerable_pkg: str,
    expected_marker_fragment: str,
) -> None:
    """Vulnerable non-win32 or win32 marker-gated entries fail audit_dependencies.py regardless of host platform."""
    observed_pylock_markers: dict[str, str] = {}

    def _hybrid_runner(
        cmd: list[str],
        cwd: Path,
        env: audit_dependencies.Mapping[str, str],
    ) -> subprocess.CompletedProcess[str]:
        if cmd[:2] in (["uv", "lock"], ["uv", "export"]):
            return audit_dependencies._default_runner(cmd, cwd, env)

        assert cmd[:7] == [
            "uv",
            "run",
            "--locked",
            "--inexact",
            "--only-group",
            "audit",
            "pip-audit",
        ]
        assert "--locked" in cmd[7:]
        assert "-s" in cmd and "osv" in cmd
        assert "--ignore-vuln" not in cmd

        temp_dir = Path(cmd[-1])
        pylock_file = temp_dir / "pylock.toml"
        assert pylock_file.is_file()
        assert pylock_file.parent != ROOT

        pylock_data = tomllib.loads(pylock_file.read_text(encoding="utf-8"))
        deps_payload: list[dict[str, object]] = []
        for pkg in pylock_data["packages"]:
            pkg_name = pkg["name"]
            pkg_ver = pkg["version"]
            if "marker" in pkg:
                observed_pylock_markers[pkg_name] = pkg["marker"]
            vulns = []
            if pkg_name == vulnerable_pkg:
                vulns.append(
                    {
                        "id": f"GHSA-MARKER-{pkg_name.upper()}",
                        "aliases": [f"CVE-2026-9999-{pkg_name}"],
                        "fix_versions": ["99.0.0"],
                    }
                )
            deps_payload.append({"name": pkg_name, "version": pkg_ver, "vulns": vulns})

        return subprocess.CompletedProcess(
            cmd,
            returncode=1,
            stdout=json.dumps({"dependencies": deps_payload, "fixes": []}),
            stderr="Found 1 known vulnerability in 1 package\n",
        )

    clean_env = {k: v for k, v in os.environ.items() if k != "UV_NO_CONFIG"}
    rc = audit_dependencies.main(
        ["--repo-root", str(ROOT)],
        env=clean_env,
        runner=_hybrid_runner,
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert expected_marker_fragment in observed_pylock_markers[vulnerable_pkg]
    assert f"GHSA-MARKER-{vulnerable_pkg.upper()}" in captured.err
    assert not (ROOT / "pylock.toml").exists()

    if os.name != "nt":
        real_uv = shutil.which("uv", path=clean_env.get("PATH"))
        assert real_uv is not None
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        uv_shim = bin_dir / "uv"
        shim_code = (
            f"#!{sys.executable}\n"
            "import json, subprocess, sys, tomllib\n"
            "from pathlib import Path\n"
            "if len(sys.argv) > 1 and sys.argv[1] in {'lock', 'export'}:\n"
            f"    raise SystemExit(subprocess.run([{real_uv!r}, *sys.argv[1:]], check=False).returncode)\n"
            "assert sys.argv[1:7] == ['run', '--locked', '--inexact', '--only-group', 'audit', 'pip-audit'], sys.argv\n"
            "assert '--ignore-vuln' not in sys.argv\n"
            "pylock = tomllib.loads((Path(sys.argv[-1]) / 'pylock.toml').read_text(encoding='utf-8'))\n"
            "deps = []\n"
            "for p in pylock['packages']:\n"
            f"    vulns = [{{'id': 'OSV-SUBPROC-TEST', 'fix_versions': ['99.0.0']}}] if p['name'] == {vulnerable_pkg!r} else []\n"
            "    deps.append({'name': p['name'], 'version': p['version'], 'vulns': vulns})\n"
            "print(json.dumps({'dependencies': deps, 'fixes': []}))\n"
            "raise SystemExit(1)\n"
        )
        uv_shim.write_text(shim_code, encoding="utf-8")
        uv_shim.chmod(uv_shim.stat().st_mode | stat.S_IXUSR)

        sub_env = {
            **clean_env,
            "PATH": f"{bin_dir}{os.pathsep}{clean_env.get('PATH', '')}",
        }
        proc = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "audit_dependencies.py"),
                "--repo-root",
                str(ROOT),
            ],
            cwd=ROOT,
            env=sub_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 1
        assert "OSV-SUBPROC-TEST" in proc.stderr
        assert not (ROOT / "pylock.toml").exists()


def test_audit_dependencies_rejects_omitted_packages_versions_and_skips(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Omitting any external package or forked version from pip-audit JSON fails closed."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "build-constraints.txt").write_text(_SAMPLE_BUILD_CONSTRAINTS, encoding="utf-8")
    (repo / "uv.lock").write_text(
        """
version = 1
requires-python = ">=3.12,<3.15"

[[package]]
name = "imednet-workspace"
version = "0.1.0"
source = { editable = "." }

[[package]]
name = "colorama"
version = "0.4.6"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "forked-pkg"
version = "1.0.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "forked-pkg"
version = "2.0.0"
source = { registry = "https://pypi.org/simple" }
""".lstrip(),
        encoding="utf-8",
    )

    def _make_runner(dependencies_json: list[dict[str, object]]):
        def _runner(
            cmd: list[str],
            cwd: Path,
            env: audit_dependencies.Mapping[str, str],
        ) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["uv", "lock"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[:2] == ["uv", "export"]:
                out_idx = cmd.index("--output-file") + 1
                Path(cmd[out_idx]).write_text(
                    'lock-version = "1.0"\npackages = []\n', encoding="utf-8"
                )
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if "-r" in cmd:
                return subprocess.CompletedProcess(cmd, 0, _SAMPLE_BUILD_AUDIT_JSON, "")
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({"dependencies": dependencies_json, "fixes": []}),
                "",
            )

        return _runner

    clean_env = {k: v for k, v in os.environ.items() if k != "UV_NO_CONFIG"}

    # Clean audit covering all external (name, version) pairs exits 0.
    full_records: list[dict[str, object]] = [
        {"name": "colorama", "version": "0.4.6", "vulns": []},
        {"name": "forked_pkg", "version": "1.0.0", "vulns": []},
        {"name": "forked-pkg", "version": "2.0.0", "vulns": []},
    ]
    assert (
        audit_dependencies.main(
            ["--repo-root", str(repo)],
            env=clean_env,
            runner=_make_runner(full_records),
        )
        == 0
    )
    assert "Audited 3 locked external packages" in capsys.readouterr().out

    # Omitting one forked version fails closed.
    partial_version_records: list[dict[str, object]] = [
        {"name": "colorama", "version": "0.4.6", "vulns": []},
        {"name": "forked-pkg", "version": "1.0.0", "vulns": []},
    ]
    assert (
        audit_dependencies.main(
            ["--repo-root", str(repo)],
            env=clean_env,
            runner=_make_runner(partial_version_records),
        )
        == 1
    )
    err_missing_ver = capsys.readouterr().err
    assert "omitted" in err_missing_ver
    assert "forked-pkg==2.0.0" in err_missing_ver

    # Skipped dependency entry fails closed.
    skipped_records: list[dict[str, object]] = [
        {"name": "colorama", "skip_reason": "no version specified"},
        {"name": "forked-pkg", "version": "1.0.0", "vulns": []},
        {"name": "forked-pkg", "version": "2.0.0", "vulns": []},
    ]
    assert (
        audit_dependencies.main(
            ["--repo-root", str(repo)],
            env=clean_env,
            runner=_make_runner(skipped_records),
        )
        == 1
    )
    assert "skipped locked dependencies" in capsys.readouterr().err


def test_workspace_audits_forbid_ignore_vuln_and_uv_no_config(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Workspace configuration and audit_dependencies.py must reject --ignore-vuln and UV_NO_CONFIG."""
    pyproject_text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    project = tomllib.loads(pyproject_text)
    lint_env = project["tool"]["hatch"]["envs"]["lint"]
    assert "python" not in lint_env
    assert "UV_NO_CONFIG" not in lint_env.get("env-vars", {})
    assert "UV_NO_CONFIG" not in pyproject_text
    assert "--ignore-vuln" not in pyproject_text

    for wf_path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        wf_text = wf_path.read_text(encoding="utf-8")
        assert "--ignore-vuln" not in wf_text, wf_path
        assert "UV_NO_CONFIG" not in wf_text, wf_path
        assert "requirements-txt" not in wf_text, wf_path

    assert audit_dependencies.main(["--ignore-vuln", "CVE-2026-0001"]) == 1
    assert "--ignore-vuln is forbidden" in capsys.readouterr().err

    assert audit_dependencies.main(["--ignore-vuln=CVE-2026-0001"]) == 1
    assert "--ignore-vuln is forbidden" in capsys.readouterr().err

    assert (
        audit_dependencies.main(
            ["--repo-root", str(ROOT)],
            env={**os.environ, "UV_NO_CONFIG": "true"},
        )
        == 1
    )
    assert "UV_NO_CONFIG must not be enabled" in capsys.readouterr().err


def test_audit_dependencies_error_paths_and_edge_cases(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Malformed lockfiles, invalid CLI options, and subprocess failures fail closed."""
    clean_env = {k: v for k, v in os.environ.items() if k != "UV_NO_CONFIG"}

    with pytest.raises(audit_dependencies.AuditDependencyError, match="Failed executing"):
        audit_dependencies._default_runner(
            [str(tmp_path / "nonexistent-binary")],
            tmp_path,
            clean_env,
        )

    missing_lock = tmp_path / "missing.lock"
    with pytest.raises(audit_dependencies.AuditDependencyError, match="Lockfile not found"):
        audit_dependencies.collect_locked_external_packages(missing_lock)

    bad_toml = tmp_path / "bad.lock"
    bad_toml.write_text("not = [valid", encoding="utf-8")
    with pytest.raises(audit_dependencies.AuditDependencyError, match="Unable to parse"):
        audit_dependencies.collect_locked_external_packages(bad_toml)

    for bad_lock_body, match_msg in (
        ("version = 1\n", "No \\[\\[package\\]\\] entries"),
        ('package = ["bad"]\n', "Malformed \\[\\[package\\]\\] entry"),
        ("[[package]]\nversion = '1.0.0'\n", "Missing package name"),
        (
            '[[package]]\nname = "ext-pkg"\nsource = { registry = "https://pypi.org/simple" }\n',
            "has no pinned version",
        ),
        (
            '[[package]]\nname = "imednet"\nversion = "0.1.0"\nsource = { editable = "." }\n',
            "No external packages discovered",
        ),
    ):
        lock_file = tmp_path / "case.lock"
        lock_file.write_text(bad_lock_body, encoding="utf-8")
        with pytest.raises(audit_dependencies.AuditDependencyError, match=match_msg):
            audit_dependencies.collect_locked_external_packages(lock_file)

    expected = {("pkg", "1.0.0")}
    for bad_json, match_msg in (
        ("{bad", "Invalid JSON output"),
        ("[]", "missing a 'dependencies' list"),
        ('{"dependencies": ["bad"]}', "Malformed dependency record"),
        ('{"dependencies": [{}]}', "missing a package name"),
        (
            '{"dependencies": [{"name": "pkg", "version": "1.0.0", "vulns": "bad"}]}',
            "Malformed 'vulns' list",
        ),
    ):
        with pytest.raises(audit_dependencies.AuditDependencyError, match=match_msg):
            audit_dependencies.verify_audit_report(bad_json, expected)

    non_mapping_vulns = audit_dependencies.verify_audit_report(
        '{"dependencies": [{"name": "pkg", "version": "1.0.0", "vulns": ["RAW-ADV-1"]}]}',
        expected,
    )
    assert non_mapping_vulns == ["pkg==1.0.0: 'RAW-ADV-1'"]

    assert (
        audit_dependencies.main(["--repo-root", str(tmp_path / "no-such-dir")], env=clean_env) == 1
    )
    assert "Repository root does not exist" in capsys.readouterr().err

    assert (
        audit_dependencies.main(
            ["--repo-root", str(ROOT), "--pip-audit-spec", "   "],
            env=clean_env,
        )
        == 1
    )
    assert "Invalid pip-audit package specification" in capsys.readouterr().err

    assert audit_dependencies.main(["--repo-root", str(ROOT), "--timeout", "0"], env=clean_env) == 1
    assert "Timeout must be positive" in capsys.readouterr().err

    repo = tmp_path / "mini_repo"
    repo.mkdir()
    (repo / "build-constraints.txt").write_text(_SAMPLE_BUILD_CONSTRAINTS, encoding="utf-8")
    (repo / "uv.lock").write_text(
        '[[package]]\nname = "pkg"\nversion = "1.0.0"\nsource = { registry = "https://pypi.org/simple" }\n',
        encoding="utf-8",
    )

    assert (
        audit_dependencies.main(
            ["--repo-root", str(repo)],
            env=clean_env,
            runner=lambda cmd, cwd, env: subprocess.CompletedProcess(cmd, 2, "", "lock drift"),
        )
        == 1
    )
    assert "uv lock --check failed: lock drift" in capsys.readouterr().err

    def _fail_export(
        cmd: list[str], cwd: Path, env: audit_dependencies.Mapping[str, str]
    ) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["uv", "lock"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(cmd, 2, "", "export error")

    assert (
        audit_dependencies.main(["--repo-root", str(repo)], env=clean_env, runner=_fail_export) == 1
    )
    assert "uv export to pylock.toml failed: export error" in capsys.readouterr().err

    def _no_pylock_written(
        cmd: list[str], cwd: Path, env: audit_dependencies.Mapping[str, str]
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, "", "")

    assert (
        audit_dependencies.main(
            ["--repo-root", str(repo)], env=clean_env, runner=_no_pylock_written
        )
        == 1
    )
    assert "uv export did not write" in capsys.readouterr().err

    observed_audit_cmds: list[list[str]] = []

    def _make_audit_stage_runner(returncode: int, stdout: str, stderr: str):
        def _runner(
            cmd: list[str], cwd: Path, env: audit_dependencies.Mapping[str, str]
        ) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["uv", "lock"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[:2] == ["uv", "export"]:
                Path(cmd[cmd.index("--output-file") + 1]).write_text(
                    'lock-version = "1.0"\npackages = []\n', encoding="utf-8"
                )
                return subprocess.CompletedProcess(cmd, 0, "", "")
            observed_audit_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)

        return _runner

    assert (
        audit_dependencies.main(
            [
                "--repo-root",
                str(repo),
                "--osv-url",
                "http://127.0.0.1:9/v1/query",
                "--max-attempts",
                "1",
            ],
            env=clean_env,
            runner=_make_audit_stage_runner(2, "", "network timeout"),
        )
        == 1
    )
    assert "pip-audit failed without JSON output: network timeout" in capsys.readouterr().err
    assert "--osv-url" in observed_audit_cmds[-1]

    clean_json = json.dumps(
        {"dependencies": [{"name": "pkg", "version": "1.0.0", "vulns": []}], "fixes": []}
    )
    assert (
        audit_dependencies.main(
            ["--repo-root", str(repo)],
            env=clean_env,
            runner=_make_audit_stage_runner(1, clean_json, "unexpected failure"),
        )
        == 1
    )
    assert (
        "pip-audit exited non-zero without findings: unexpected failure" in capsys.readouterr().err
    )


def test_audit_dependencies_locked_group_default_and_uvx_override(
    tmp_path: Path,
) -> None:
    """Default and pinned-spec runs use locked audit group; non-default specs fall back to uvx."""
    repo = tmp_path / "mini_repo"
    repo.mkdir()
    (repo / "build-constraints.txt").write_text(_SAMPLE_BUILD_CONSTRAINTS, encoding="utf-8")
    (repo / "uv.lock").write_text(
        '[[package]]\nname = "pkg"\nversion = "1.0.0"\nsource = { registry = "https://pypi.org/simple" }\n',
        encoding="utf-8",
    )

    clean_env = {k: v for k, v in os.environ.items() if k != "UV_NO_CONFIG"}
    clean_json = json.dumps(
        {"dependencies": [{"name": "pkg", "version": "1.0.0", "vulns": []}], "fixes": []}
    )
    observed_audit_cmds: list[list[str]] = []

    def _capture_runner(
        cmd: list[str],
        cwd: Path,
        env: audit_dependencies.Mapping[str, str],
    ) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["uv", "lock"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:2] == ["uv", "export"]:
            Path(cmd[cmd.index("--output-file") + 1]).write_text(
                'lock-version = "1.0"\npackages = []\n', encoding="utf-8"
            )
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if "-r" in cmd:
            return subprocess.CompletedProcess(cmd, 0, _SAMPLE_BUILD_AUDIT_JSON, "")
        observed_audit_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, clean_json, "")

    default_spec = audit_dependencies.load_default_pip_audit_spec(ROOT)

    # 1. Default invocation without --pip-audit-spec uses locked audit group (even when tmp repo lacks pyproject.toml).
    assert (
        audit_dependencies.main(
            ["--repo-root", str(repo)],
            env=clean_env,
            runner=_capture_runner,
        )
        == 0
    )
    assert observed_audit_cmds[-1][:7] == [
        "uv",
        "run",
        "--locked",
        "--inexact",
        "--only-group",
        "audit",
        "pip-audit",
    ]
    assert observed_audit_cmds[-1][7:-1] == [
        "--locked",
        "-s",
        "osv",
        "--timeout",
        str(audit_dependencies.DEFAULT_TIMEOUT_SECONDS),
        "-f",
        "json",
    ]

    # 2. Passing --pip-audit-spec equal to the pinned default still routes through the locked audit group.
    assert (
        audit_dependencies.main(
            ["--repo-root", str(repo), "--pip-audit-spec", f"  {default_spec}  "],
            env=clean_env,
            runner=_capture_runner,
        )
        == 0
    )
    assert observed_audit_cmds[-1][:7] == [
        "uv",
        "run",
        "--locked",
        "--inexact",
        "--only-group",
        "audit",
        "pip-audit",
    ]

    # 3. Passing a non-default --pip-audit-spec falls back to uvx --from.
    override_spec = "pip-audit==2.9.0"
    assert override_spec != default_spec
    assert (
        audit_dependencies.main(
            ["--repo-root", str(repo), "--pip-audit-spec", override_spec],
            env=clean_env,
            runner=_capture_runner,
        )
        == 0
    )
    assert observed_audit_cmds[-1][:4] == [
        "uvx",
        "--from",
        override_spec,
        "pip-audit",
    ]
    assert observed_audit_cmds[-1][4:-1] == [
        "--locked",
        "-s",
        "osv",
        "--timeout",
        str(audit_dependencies.DEFAULT_TIMEOUT_SECONDS),
        "-f",
        "json",
    ]


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "expected"),
    [
        (
            1,
            "",
            "502 Server Error: Bad Gateway for url: https://api.osv.dev/v1/query",
            True,
        ),
        (1, "", "500 Internal Server Error for url: https://api.osv.dev/v1/query", True),
        (1, "", "503 Service Unavailable", True),
        (1, "", "504 Gateway Timeout", True),
        (1, "", "429 Client Error: Too Many Requests for url: https://api.osv.dev/v1/query", True),
        (1, "", "HTTP 429 Too Many Requests", True),
        (1, "", "requests.exceptions.ConnectionError: Connection aborted", True),
        (1, "", "requests.exceptions.ReadTimeout: Read timed out", True),
        (1, "", "requests.exceptions.ConnectTimeout: Connect timed out", True),
        (1, "", "requests.exceptions.Timeout: timed out", True),
        (1, "", "ConnectionResetError: [Errno 104] Connection reset by peer", True),
        (2, "", "network timeout", True),
        (0, "", "502 Server Error", False),
        (1, '{"dependencies": []}', "502 Server Error", False),
        (1, "{malformed", "503 Service Unavailable", False),
        (1, "", "", False),
        (1, "", "400 Client Error: Bad Request for url: https://api.osv.dev/v1/query", False),
        (1, "", "401 Client Error: Unauthorized", False),
        (1, "", "403 Client Error: Forbidden", False),
        (1, "", "404 Client Error: Not Found for url: https://api.osv.dev/v1/query", False),
        (2, "", "pip-audit: error: argument --timeout: invalid int value: 'abc'", False),
        (2, "", "usage: pip-audit [-h]\npip-audit: error: unrecognized arguments: --bogus", False),
        (1, "", "unexpected failure", False),
    ],
)
def test_is_transient_osv_failure_classification(
    returncode: int,
    stdout: str,
    stderr: str,
    expected: bool,
) -> None:
    """Transient OSV classifier matches only empty-stdout non-zero 5xx/429/transport errors."""
    result = subprocess.CompletedProcess(["pip-audit"], returncode, stdout, stderr)
    assert audit_dependencies._is_transient_osv_failure(result) is expected


def test_audit_dependencies_retries_transient_osv_errors_with_exponential_backoff(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Transient OSV failures retry with exponential backoff and reuse exported pylock.toml."""
    repo = tmp_path / "mini_repo"
    repo.mkdir()
    (repo / "build-constraints.txt").write_text(_SAMPLE_BUILD_CONSTRAINTS, encoding="utf-8")
    (repo / "uv.lock").write_text(
        '[[package]]\nname = "pkg"\nversion = "1.0.0"\nsource = { registry = "https://pypi.org/simple" }\n',
        encoding="utf-8",
    )

    clean_env = {k: v for k, v in os.environ.items() if k != "UV_NO_CONFIG"}
    clean_json = json.dumps(
        {"dependencies": [{"name": "pkg", "version": "1.0.0", "vulns": []}], "fixes": []}
    )

    lock_calls = 0
    export_calls = 0
    audit_targets: list[str] = []
    audit_responses = iter(
        [
            subprocess.CompletedProcess(
                ["pip-audit"],
                1,
                "",
                "pip_audit._service.interface.ServiceError: 502 Server Error: Bad Gateway "
                "for url: https://api.osv.dev/v1/query",
            ),
            subprocess.CompletedProcess(
                ["pip-audit"],
                1,
                "",
                "429 Client Error: Too Many Requests for url: https://api.osv.dev/v1/query",
            ),
            subprocess.CompletedProcess(["pip-audit"], 0, clean_json, ""),
        ]
    )

    def _runner(
        cmd: list[str],
        cwd: Path,
        env: audit_dependencies.Mapping[str, str],
    ) -> subprocess.CompletedProcess[str]:
        nonlocal lock_calls, export_calls
        if cmd[:2] == ["uv", "lock"]:
            lock_calls += 1
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:2] == ["uv", "export"]:
            export_calls += 1
            Path(cmd[cmd.index("--output-file") + 1]).write_text(
                'lock-version = "1.0"\npackages = []\n', encoding="utf-8"
            )
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if "-r" in cmd:
            return subprocess.CompletedProcess(cmd, 0, _SAMPLE_BUILD_AUDIT_JSON, "")
        audit_targets.append(cmd[-1])
        assert (Path(cmd[-1]) / "pylock.toml").is_file()
        return next(audit_responses)

    sleeps: list[float] = []
    rc = audit_dependencies.main(
        ["--repo-root", str(repo)],
        env=clean_env,
        runner=_runner,
        sleep_fn=sleeps.append,
    )
    captured = capsys.readouterr()

    assert rc == 0
    assert lock_calls == 1
    assert export_calls == 1
    assert len(audit_targets) == 3
    assert len(set(audit_targets)) == 1
    assert sleeps == [2.0, 4.0]
    assert "attempt 1/3; retrying in 2s" in captured.err
    assert "attempt 2/3; retrying in 4s" in captured.err
    assert "Audited 1 locked external packages" in captured.out


def test_audit_dependencies_exhausted_retries_fail_closed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Persistent transient OSV errors fail closed with exit code 1 after max_attempts."""
    repo = tmp_path / "mini_repo"
    repo.mkdir()
    (repo / "build-constraints.txt").write_text(_SAMPLE_BUILD_CONSTRAINTS, encoding="utf-8")
    (repo / "uv.lock").write_text(
        '[[package]]\nname = "pkg"\nversion = "1.0.0"\nsource = { registry = "https://pypi.org/simple" }\n',
        encoding="utf-8",
    )

    clean_env = {k: v for k, v in os.environ.items() if k != "UV_NO_CONFIG"}
    audit_calls = 0

    def _runner(
        cmd: list[str],
        cwd: Path,
        env: audit_dependencies.Mapping[str, str],
    ) -> subprocess.CompletedProcess[str]:
        nonlocal audit_calls
        if cmd[:2] == ["uv", "lock"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:2] == ["uv", "export"]:
            Path(cmd[cmd.index("--output-file") + 1]).write_text(
                'lock-version = "1.0"\npackages = []\n', encoding="utf-8"
            )
            return subprocess.CompletedProcess(cmd, 0, "", "")
        audit_calls += 1
        return subprocess.CompletedProcess(
            cmd,
            1,
            "",
            "503 Service Unavailable for url: https://api.osv.dev/v1/query",
        )

    sleeps: list[float] = []
    rc = audit_dependencies.main(
        ["--repo-root", str(repo), "--max-attempts", "3", "--retry-backoff-seconds", "1.5"],
        env=clean_env,
        runner=_runner,
        sleep_fn=sleeps.append,
    )
    captured = capsys.readouterr()

    assert rc == 1
    assert audit_calls == 3
    assert sleeps == [1.5, 3.0]
    assert "pip-audit failed without JSON output: 503 Service Unavailable" in captured.err


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "expected_err"),
    [
        (
            1,
            "",
            "400 Client Error: Bad Request for url: https://api.osv.dev/v1/query",
            "pip-audit failed without JSON output: 400 Client Error",
        ),
        (
            1,
            "",
            "404 Client Error: Not Found for url: https://api.osv.dev/v1/query",
            "pip-audit failed without JSON output: 404 Client Error",
        ),
        (
            2,
            "",
            "pip-audit: error: argument --timeout: invalid int value: 'bad'",
            "pip-audit failed without JSON output:",
        ),
        (
            1,
            json.dumps(
                {
                    "dependencies": [
                        {
                            "name": "pkg",
                            "version": "1.0.0",
                            "vulns": [{"id": "GHSA-TEST-1", "fix_versions": ["1.0.1"]}],
                        }
                    ],
                    "fixes": [],
                }
            ),
            "502 Server Error",
            "GHSA-TEST-1",
        ),
        (
            1,
            "{not-valid-json",
            "503 Service Unavailable",
            "Invalid JSON output from pip-audit",
        ),
    ],
)
def test_audit_dependencies_does_not_retry_non_transient_failures(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    returncode: int,
    stdout: str,
    stderr: str,
    expected_err: str,
) -> None:
    """Non-transient errors and runs emitting stdout/JSON exit immediately without retries."""
    repo = tmp_path / "mini_repo"
    repo.mkdir()
    (repo / "build-constraints.txt").write_text(_SAMPLE_BUILD_CONSTRAINTS, encoding="utf-8")
    (repo / "uv.lock").write_text(
        '[[package]]\nname = "pkg"\nversion = "1.0.0"\nsource = { registry = "https://pypi.org/simple" }\n',
        encoding="utf-8",
    )

    clean_env = {k: v for k, v in os.environ.items() if k != "UV_NO_CONFIG"}
    audit_calls = 0

    def _runner(
        cmd: list[str],
        cwd: Path,
        env: audit_dependencies.Mapping[str, str],
    ) -> subprocess.CompletedProcess[str]:
        nonlocal audit_calls
        if cmd[:2] == ["uv", "lock"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:2] == ["uv", "export"]:
            Path(cmd[cmd.index("--output-file") + 1]).write_text(
                'lock-version = "1.0"\npackages = []\n', encoding="utf-8"
            )
            return subprocess.CompletedProcess(cmd, 0, "", "")
        audit_calls += 1
        return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)

    sleeps: list[float] = []
    rc = audit_dependencies.main(
        ["--repo-root", str(repo), "--max-attempts", "3", "--retry-backoff-seconds", "2.0"],
        env=clean_env,
        runner=_runner,
        sleep_fn=sleeps.append,
    )
    captured = capsys.readouterr()

    assert rc == 1
    assert audit_calls == 1
    assert sleeps == []
    assert expected_err in captured.err


def test_audit_dependencies_validates_retry_cli_arguments(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Invalid --max-attempts and --retry-backoff-seconds values fail closed before subprocesses."""
    repo = tmp_path / "mini_repo"
    repo.mkdir()
    (repo / "build-constraints.txt").write_text(_SAMPLE_BUILD_CONSTRAINTS, encoding="utf-8")
    (repo / "uv.lock").write_text(
        '[[package]]\nname = "pkg"\nversion = "1.0.0"\nsource = { registry = "https://pypi.org/simple" }\n',
        encoding="utf-8",
    )

    clean_env = {k: v for k, v in os.environ.items() if k != "UV_NO_CONFIG"}
    runner_called = False

    def _fail_if_called(
        cmd: list[str],
        cwd: Path,
        env: audit_dependencies.Mapping[str, str],
    ) -> subprocess.CompletedProcess[str]:
        nonlocal runner_called
        runner_called = True
        return subprocess.CompletedProcess(cmd, 0, "", "")

    for bad_args, expected_msg in (
        (["--max-attempts", "0"], "max_attempts must be at least 1"),
        (["--max-attempts", "-2"], "max_attempts must be at least 1"),
        (["--retry-backoff-seconds", "-0.5"], "retry_backoff_seconds must be a finite number >= 0"),
        (["--retry-backoff-seconds", "nan"], "retry_backoff_seconds must be a finite number >= 0"),
        (["--retry-backoff-seconds", "inf"], "retry_backoff_seconds must be a finite number >= 0"),
    ):
        rc = audit_dependencies.main(
            ["--repo-root", str(repo), *bad_args],
            env=clean_env,
            runner=_fail_if_called,
        )
        assert rc == 1
        assert expected_msg in capsys.readouterr().err
        assert not runner_called

    clean_json = json.dumps(
        {"dependencies": [{"name": "pkg", "version": "1.0.0", "vulns": []}], "fixes": []}
    )
    audit_calls = 0

    def _zero_backoff_runner(
        cmd: list[str],
        cwd: Path,
        env: audit_dependencies.Mapping[str, str],
    ) -> subprocess.CompletedProcess[str]:
        nonlocal audit_calls
        if cmd[:2] == ["uv", "lock"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:2] == ["uv", "export"]:
            Path(cmd[cmd.index("--output-file") + 1]).write_text(
                'lock-version = "1.0"\npackages = []\n', encoding="utf-8"
            )
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if "-r" in cmd:
            return subprocess.CompletedProcess(cmd, 0, _SAMPLE_BUILD_AUDIT_JSON, "")
        audit_calls += 1
        if audit_calls == 1:
            return subprocess.CompletedProcess(cmd, 1, "", "ConnectionError: reset")
        return subprocess.CompletedProcess(cmd, 0, clean_json, "")

    sleeps: list[float] = []
    rc = audit_dependencies.main(
        ["--repo-root", str(repo), "--max-attempts", "2", "--retry-backoff-seconds", "0"],
        env=clean_env,
        runner=_zero_backoff_runner,
        sleep_fn=sleeps.append,
    )
    assert rc == 0
    assert audit_calls == 2
    assert sleeps == [0.0]
