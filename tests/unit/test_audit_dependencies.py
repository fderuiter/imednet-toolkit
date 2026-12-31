"""Unit and contract tests for build-constraints.txt parsing and auditing."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from scripts import audit_dependencies

ROOT = Path(__file__).resolve().parents[2]
_DUMMY_SHA256 = "0" * 64
_DUMMY_SHA256_ALT = "a" * 64
_MINIMAL_UV_LOCK = (
    '[[package]]\nname = "pkg"\nversion = "1.0.0"\n'
    'source = { registry = "https://pypi.org/simple" }\n'
)
_MINIMAL_UV_LOCK_JSON = json.dumps(
    {"dependencies": [{"name": "pkg", "version": "1.0.0", "vulns": []}], "fixes": []}
)


def _write_mini_repo(tmp_path: Path, build_constraints_text: str | None) -> Path:
    """Create a minimal repository directory with uv.lock and optional build-constraints.txt."""
    repo = tmp_path / "mini_repo"
    repo.mkdir()
    (repo / "uv.lock").write_text(_MINIMAL_UV_LOCK, encoding="utf-8")
    if build_constraints_text is not None:
        (repo / "build-constraints.txt").write_text(build_constraints_text, encoding="utf-8")
    return repo


def test_collect_build_constraint_packages_reads_repository_lock() -> None:
    """Repository build-constraints.txt hash-pins hatchling and its full transitive closure."""
    packages = audit_dependencies.collect_build_constraint_packages(ROOT / "build-constraints.txt")
    assert ("hatchling", "1.33.0") in packages
    package_names = {name for name, _ in packages}
    assert {
        "editables",
        "hatchling",
        "packaging",
        "pathspec",
        "pluggy",
        "tomlkit",
        "trove-classifiers",
    }.issubset(package_names)


def test_collect_build_constraint_packages_handles_continuations_and_markers(
    tmp_path: Path,
) -> None:
    """Parser supports line continuations, comments, PEP 503 normalization, and markers."""
    constraints = tmp_path / "build-constraints.txt"
    constraints.write_text(
        "\n".join(
            [
                "# Generated constraints",
                "Hatchling==1.33.0 \\",
                f"    --hash=sha256:{_DUMMY_SHA256} \\",
                f"    --hash=sha256:{_DUMMY_SHA256_ALT}",
                "    # via root",
                f"trove_classifiers==2026.9.21.13 ; python_version >= '3.12' "
                f"--hash=sha256:{_DUMMY_SHA256}  # inline comment",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    parsed = audit_dependencies.collect_build_constraint_packages(constraints)
    assert parsed == {
        ("hatchling", "1.33.0"),
        ("trove-classifiers", "2026.9.21.13"),
    }


@pytest.mark.parametrize(
    ("content", "expected_match"),
    [
        ("# comments only\n\n", "No pinned build packages discovered"),
        ("hatchling==1.33.0\n", "missing a --hash=sha256"),
        (f"hatchling>=1.33.0 --hash=sha256:{_DUMMY_SHA256}\n", "must use exact '==' pin"),
        ("hatchling==1.33.0 --hash=sha256:short\n", "Invalid SHA-256 hash token"),
        ("hatchling==1.33.0 --hash=md5:00000000000000000000000000000000\n", "Invalid SHA-256"),
        ("-r other.txt\n", "Unsupported option"),
    ],
)
def test_collect_build_constraint_packages_rejects_invalid_entries(
    tmp_path: Path,
    content: str,
    expected_match: str,
) -> None:
    """Malformed, unpinned, or unhashed build-constraints entries fail closed."""
    constraints = tmp_path / "build-constraints.txt"
    constraints.write_text(content, encoding="utf-8")

    with pytest.raises(audit_dependencies.AuditDependencyError, match=expected_match):
        audit_dependencies.collect_build_constraint_packages(constraints)


def test_collect_build_constraint_packages_rejects_missing_file(tmp_path: Path) -> None:
    """Missing build-constraints.txt raises AuditDependencyError."""
    with pytest.raises(audit_dependencies.AuditDependencyError, match="Build constraints file"):
        audit_dependencies.collect_build_constraint_packages(tmp_path / "build-constraints.txt")


def test_build_requirements_pip_audit_command_flags_and_override(tmp_path: Path) -> None:
    """Requirements audit command enforces --disable-pip, --require-hashes, OSV, and JSON output."""
    constraints = tmp_path / "build-constraints.txt"
    cmd = audit_dependencies.build_requirements_pip_audit_command(
        repo_root=ROOT,
        requirements_path=constraints,
        osv_url="http://127.0.0.1:9/v1/query",
    )
    assert cmd[:7] == list(audit_dependencies.LOCKED_AUDIT_CMD_PREFIX)
    assert cmd[7:] == [
        "-r",
        str(constraints),
        "--disable-pip",
        "--require-hashes",
        "-s",
        "osv",
        "--timeout",
        str(audit_dependencies.DEFAULT_TIMEOUT_SECONDS),
        "-f",
        "json",
        "--osv-url",
        "http://127.0.0.1:9/v1/query",
    ]
    assert "--ignore-vuln" not in cmd

    override_cmd = audit_dependencies.build_requirements_pip_audit_command(
        repo_root=ROOT,
        requirements_path=constraints,
        pip_audit_spec="pip-audit==2.9.0",
    )
    assert override_cmd[:4] == ["uvx", "--from", "pip-audit==2.9.0", "pip-audit"]
    assert "--disable-pip" in override_cmd
    assert "--require-hashes" in override_cmd


def test_audit_dependencies_audits_build_constraints_and_fails_closed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """audit_dependencies verifies 100% coverage and fails closed on build-constraint issues."""
    build_constraints_text = (
        f"hatchling==1.33.0 \\\n    --hash=sha256:{_DUMMY_SHA256}\n"
        f"packaging==26.4 \\\n    --hash=sha256:{_DUMMY_SHA256_ALT}\n"
    )
    repo = _write_mini_repo(tmp_path, build_constraints_text)
    clean_env = {k: v for k, v in os.environ.items() if k != "UV_NO_CONFIG"}
    observed_build_cmds: list[list[str]] = []

    def _make_runner(build_returncode: int, build_payload: dict[str, object]):
        def _runner(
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
                observed_build_cmds.append(cmd)
                return subprocess.CompletedProcess(
                    cmd,
                    build_returncode,
                    json.dumps(build_payload),
                    "",
                )
            return subprocess.CompletedProcess(cmd, 0, _MINIMAL_UV_LOCK_JSON, "")

        return _runner

    # 1. Clean audit of uv.lock and build-constraints.txt exits 0.
    clean_build_payload: dict[str, object] = {
        "dependencies": [
            {"name": "hatchling", "version": "1.33.0", "vulns": []},
            {"name": "packaging", "version": "26.4", "vulns": []},
        ],
        "fixes": [],
    }
    rc = audit_dependencies.main(
        ["--repo-root", str(repo)],
        env=clean_env,
        runner=_make_runner(0, clean_build_payload),
    )
    captured = capsys.readouterr()
    assert rc == 0
    assert "2 build-constraint packages in build-constraints.txt" in captured.out
    assert observed_build_cmds
    assert "--disable-pip" in observed_build_cmds[-1]
    assert "--require-hashes" in observed_build_cmds[-1]
    assert str(repo / "build-constraints.txt") in observed_build_cmds[-1]

    # 2. Vulnerability in a build-constraint package fails closed.
    vuln_build_payload: dict[str, object] = {
        "dependencies": [
            {"name": "hatchling", "version": "1.33.0", "vulns": []},
            {
                "name": "packaging",
                "version": "26.4",
                "vulns": [{"id": "GHSA-BUILD-0001", "fix_versions": ["26.5"]}],
            },
        ],
        "fixes": [],
    }
    rc = audit_dependencies.main(
        ["--repo-root", str(repo)],
        env=clean_env,
        runner=_make_runner(1, vuln_build_payload),
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert "build-constraints.txt" in captured.err
    assert "GHSA-BUILD-0001" in captured.err

    # 3. Omitting any parsed build-constraint package fails closed.
    missing_pkg_payload: dict[str, object] = {
        "dependencies": [{"name": "hatchling", "version": "1.33.0", "vulns": []}],
        "fixes": [],
    }
    rc = audit_dependencies.main(
        ["--repo-root", str(repo)],
        env=clean_env,
        runner=_make_runner(0, missing_pkg_payload),
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert "from build-constraints.txt" in captured.err
    assert "packaging==26.4" in captured.err

    # 4. Skipped build-constraint package fails closed.
    skipped_pkg_payload: dict[str, object] = {
        "dependencies": [
            {"name": "hatchling", "version": "1.33.0", "vulns": []},
            {"name": "packaging", "skip_reason": "hash verification skipped"},
        ],
        "fixes": [],
    }
    rc = audit_dependencies.main(
        ["--repo-root", str(repo)],
        env=clean_env,
        runner=_make_runner(0, skipped_pkg_payload),
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert "skipped locked dependencies" in captured.err


def test_audit_dependencies_fails_closed_when_build_constraints_missing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Missing build-constraints.txt fails closed before running subprocesses."""
    repo = _write_mini_repo(tmp_path, build_constraints_text=None)
    clean_env = {k: v for k, v in os.environ.items() if k != "UV_NO_CONFIG"}

    rc = audit_dependencies.main(["--repo-root", str(repo)], env=clean_env)
    captured = capsys.readouterr()
    assert rc == 1
    assert "Build constraints file not found" in captured.err


def test_audit_dependencies_retries_transient_osv_errors_on_build_constraints(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Transient OSV failures during build-constraints.txt audit retry with backoff."""
    repo = _write_mini_repo(
        tmp_path,
        f"hatchling==1.33.0 \\\n    --hash=sha256:{_DUMMY_SHA256}\n",
    )
    clean_env = {k: v for k, v in os.environ.items() if k != "UV_NO_CONFIG"}
    build_attempts = 0
    clean_build_json = json.dumps(
        {"dependencies": [{"name": "hatchling", "version": "1.33.0", "vulns": []}], "fixes": []}
    )

    def _runner(
        cmd: list[str],
        cwd: Path,
        env: audit_dependencies.Mapping[str, str],
    ) -> subprocess.CompletedProcess[str]:
        nonlocal build_attempts
        if cmd[:2] == ["uv", "lock"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:2] == ["uv", "export"]:
            Path(cmd[cmd.index("--output-file") + 1]).write_text(
                'lock-version = "1.0"\npackages = []\n', encoding="utf-8"
            )
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if "-r" in cmd:
            build_attempts += 1
            if build_attempts == 1:
                return subprocess.CompletedProcess(cmd, 1, "", "503 Service Unavailable")
            return subprocess.CompletedProcess(cmd, 0, clean_build_json, "")
        return subprocess.CompletedProcess(cmd, 0, _MINIMAL_UV_LOCK_JSON, "")

    sleeps: list[float] = []
    rc = audit_dependencies.main(
        ["--repo-root", str(repo), "--max-attempts", "2", "--retry-backoff-seconds", "1.0"],
        env=clean_env,
        runner=_runner,
        sleep_fn=sleeps.append,
    )
    captured = capsys.readouterr()
    assert rc == 0
    assert build_attempts == 2
    assert sleeps == [1.0]
    assert "1 build-constraint packages in build-constraints.txt" in captured.out
