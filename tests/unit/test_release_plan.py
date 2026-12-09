"""Unit tests for scripts/release_plan.py manifest version diffing and historical commit replay."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from scripts.release_plan import (
    discover_active_packages,
    load_manifest_at_ref,
    main,
    plan_release_packages,
    plan_release_packages_from_paths,
    resolve_release_packages_from_git,
    resolve_release_packages_from_paths,
    validate_git_ref,
)

ROOT = Path(__file__).resolve().parents[2]
ACTIVE_WORKSPACE_PACKAGES = [
    "core",
    "plugins-sinks",
    "plugins-tui",
    "plugins-workflows",
    "providers-airflow",
]

HISTORICAL_RELEASE_COMMITS: list[tuple[str, dict[str, str], dict[str, str], list[str]]] = [
    (
        "ec96f82e",
        {
            "packages/core": "1.1.0",
            "packages/providers-airflow": "1.1.0",
            "packages/plugins-workflows": "1.1.0",
            "packages/plugins-sinks": "1.0.1",
        },
        {
            "packages/core": "1.2.0",
            "packages/providers-airflow": "1.2.0",
            "packages/plugins-workflows": "1.2.0",
            "packages/plugins-sinks": "1.1.0",
            "packages/plugins-tui": "0.1.0",
        },
        ["core", "plugins-sinks", "plugins-tui", "plugins-workflows", "providers-airflow"],
    ),
    (
        "af7b200d",
        {
            "packages/core": "1.0.0",
            "packages/providers-airflow": "1.0.0",
            "packages/plugins-workflows": "1.0.0",
            "packages/plugins-sinks": "1.0.0",
        },
        {
            "packages/core": "1.1.0",
            "packages/providers-airflow": "1.1.0",
            "packages/plugins-workflows": "1.1.0",
            "packages/plugins-sinks": "1.0.1",
        },
        ["core", "plugins-sinks", "plugins-workflows", "providers-airflow"],
    ),
    (
        "9c9ed462",
        {
            "packages/core": "0.11.0",
            "packages/providers-airflow": "0.8.0",
            "packages/plugins-workflows": "0.8.0",
            "packages/plugins-sinks": "0.2.0",
        },
        {
            "packages/core": "1.0.0",
            "packages/providers-airflow": "1.0.0",
            "packages/plugins-workflows": "1.0.0",
            "packages/plugins-sinks": "1.0.0",
        },
        ["core", "plugins-sinks", "plugins-workflows", "providers-airflow"],
    ),
    (
        "116c9968",
        {
            "packages/core": "0.10.1",
            "packages/providers-airflow": "0.7.0",
            "packages/plugins-workflows": "0.7.0",
            "packages/plugins-sinks": "0.2.0",
        },
        {
            "packages/core": "0.11.0",
            "packages/providers-airflow": "0.8.0",
            "packages/plugins-workflows": "0.8.0",
            "packages/plugins-sinks": "0.2.0",
        },
        ["core", "plugins-workflows", "providers-airflow"],
    ),
    (
        "5aad1bbf",
        {
            "packages/core": "0.10.0",
            "packages/providers-airflow": "0.7.0",
            "packages/plugins-workflows": "0.7.0",
            "packages/plugins-sinks": "0.2.0",
        },
        {
            "packages/core": "0.10.1",
            "packages/providers-airflow": "0.7.0",
            "packages/plugins-workflows": "0.7.0",
            "packages/plugins-sinks": "0.2.0",
        },
        ["core"],
    ),
    (
        "40025bb7",
        {
            "packages/core": "0.9.1",
            "packages/providers-airflow": "0.7.0",
            "packages/plugins-workflows": "0.7.0",
            "packages/plugins-sinks": "0.2.0",
        },
        {
            "packages/core": "0.10.0",
            "packages/providers-airflow": "0.7.0",
            "packages/plugins-workflows": "0.7.0",
            "packages/plugins-sinks": "0.2.0",
        },
        ["core"],
    ),
    (
        "826979f3",
        {
            "packages/core": "0.9.0",
            "packages/providers-airflow": "0.7.0",
            "packages/plugins-workflows": "0.7.0",
            "packages/plugins-sinks": "0.2.0",
            "packages/plugins-streamlit": "0.3.0",
        },
        {
            "packages/core": "0.9.1",
            "packages/providers-airflow": "0.7.0",
            "packages/plugins-workflows": "0.7.0",
            "packages/plugins-sinks": "0.2.0",
            "packages/plugins-streamlit": "0.3.1",
        },
        ["core"],
    ),
    (
        "e60026f3",
        {
            "packages/core": "0.8.0",
            "packages/providers-airflow": "0.6.0",
            "packages/plugins-workflows": "0.6.0",
            "packages/plugins-sinks": "0.1.0",
            "packages/plugins-streamlit": "0.2.0",
        },
        {
            "packages/core": "0.9.0",
            "packages/providers-airflow": "0.7.0",
            "packages/plugins-workflows": "0.7.0",
            "packages/plugins-sinks": "0.2.0",
            "packages/plugins-streamlit": "0.3.0",
        },
        ["core", "plugins-sinks", "plugins-workflows", "providers-airflow"],
    ),
    (
        "953b2272",
        {
            "packages/core": "0.7.0",
            "packages/providers-airflow": "0.5.2",
            "packages/plugins-workflows": "0.5.3",
            "packages/plugins-streamlit": "0.1.0",
        },
        {
            "packages/core": "0.8.0",
            "packages/providers-airflow": "0.6.0",
            "packages/plugins-workflows": "0.6.0",
            "packages/plugins-streamlit": "0.2.0",
        },
        ["core", "plugins-workflows", "providers-airflow"],
    ),
    (
        "8de8f16e",
        {
            "packages/core": "0.6.2",
            "packages/providers-airflow": "0.5.2",
            "packages/plugins-workflows": "0.5.2",
        },
        {
            "packages/core": "0.7.0",
            "packages/providers-airflow": "0.5.2",
            "packages/plugins-workflows": "0.5.3",
        },
        ["core", "plugins-workflows"],
    ),
    (
        "735d7055",
        {
            "packages/core": "0.6.1",
            "packages/providers-airflow": "0.5.2",
            "packages/plugins-workflows": "0.5.2",
        },
        {
            "packages/core": "0.6.2",
            "packages/providers-airflow": "0.5.2",
            "packages/plugins-workflows": "0.5.2",
        },
        ["core"],
    ),
    (
        "dcd32977",
        {
            "packages/core": "0.6.1",
            "packages/providers-airflow": "0.5.2",
            "packages/plugins-workflows": "0.5.1",
        },
        {
            "packages/core": "0.6.1",
            "packages/providers-airflow": "0.5.2",
            "packages/plugins-workflows": "0.5.2",
        },
        ["plugins-workflows"],
    ),
    (
        "32f260ce",
        {
            "packages/core": "0.6.0",
            "packages/providers-airflow": "0.5.1",
            "packages/plugins-workflows": "0.5.1",
        },
        {
            "packages/core": "0.6.1",
            "packages/providers-airflow": "0.5.2",
            "packages/plugins-workflows": "0.5.1",
        },
        ["core", "plugins-workflows", "providers-airflow"][::2],
    ),
]


def test_discover_active_packages_matches_workspace() -> None:
    assert discover_active_packages(ROOT) == ACTIVE_WORKSPACE_PACKAGES


def test_plan_release_packages_handles_added_changed_unchanged_removed_and_retired() -> None:
    base = {
        "./packages/core": "1.1.0",
        r"packages\plugins-sinks": "1.0.1",
        "packages/plugins-workflows": "1.1.0",
        "packages/plugins-streamlit": "0.3.0",
        "packages/retired-removed": "0.1.0",
    }
    head = {
        "packages/providers-airflow": "1.2.0",
        "packages/core": "1.2.0",
        "packages/plugins-sinks": "1.0.1",
        "packages/plugins-workflows": "1.1.0",
        "packages/plugins-streamlit": "0.3.1",
        ".": "0.1.0",
    }
    selected = plan_release_packages(base, head, ACTIVE_WORKSPACE_PACKAGES)
    assert selected == ["core", "providers-airflow"]


def test_plan_release_packages_rejects_invalid_manifest_entries() -> None:
    with pytest.raises(ValueError, match="string versions"):
        plan_release_packages({}, {"packages/core": 120}, ACTIVE_WORKSPACE_PACKAGES)

    with pytest.raises(ValueError, match="empty version string"):
        plan_release_packages({}, {"packages/core": "   "}, ACTIVE_WORKSPACE_PACKAGES)


@pytest.mark.parametrize(
    "bad_ref",
    [
        "",
        "   ",
        "--output=/tmp/pwn",
        "-n",
        "HEAD..origin/main",
        "HEAD:.release-please-manifest.json",
        "HEAD; echo pwned",
        "HEAD\nmain",
    ],
)
def test_validate_git_ref_rejects_unsafe_inputs(bad_ref: str) -> None:
    with pytest.raises(ValueError, match="Unsafe or invalid git revision"):
        validate_git_ref(bad_ref)


@pytest.mark.parametrize(
    "commit_sha,base_manifest,head_manifest,expected",
    HISTORICAL_RELEASE_COMMITS,
)
def test_historical_release_manifest_snapshots_replay(
    tmp_path: Path,
    commit_sha: str,
    base_manifest: dict[str, str],
    head_manifest: dict[str, str],
    expected: list[str],
) -> None:
    assert (
        plan_release_packages(base_manifest, head_manifest, ACTIVE_WORKSPACE_PACKAGES) == expected
    )

    git_bin = shutil.which("git")
    if git_bin is None:
        return

    repo_dir = tmp_path / f"replay_{commit_sha}"
    repo_dir.mkdir()
    for pkg in ACTIVE_WORKSPACE_PACKAGES:
        pkg_toml = repo_dir / "packages" / pkg / "pyproject.toml"
        pkg_toml.parent.mkdir(parents=True, exist_ok=True)
        pkg_toml.write_text(f'[project]\nname = "{pkg}"\nversion = "1.0.0"\n', encoding="utf-8")

    subprocess.run([git_bin, "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        [git_bin, "config", "user.email", "replay@example.com"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [git_bin, "config", "user.name", "replay"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )

    (repo_dir / ".release-please-manifest.json").write_text(
        json.dumps(base_manifest, indent=2) + "\n", encoding="utf-8"
    )
    (repo_dir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    subprocess.run([git_bin, "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        [git_bin, "commit", "-m", "before"], cwd=repo_dir, check=True, capture_output=True
    )

    (repo_dir / ".release-please-manifest.json").write_text(
        json.dumps(head_manifest, indent=2) + "\n", encoding="utf-8"
    )
    (repo_dir / "uv.lock").write_text("version = 2\n", encoding="utf-8")
    subprocess.run([git_bin, "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        [git_bin, "commit", "-m", f"chore: release main ({commit_sha})"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )

    assert resolve_release_packages_from_git(repo_dir) == expected

    # Also verify live git commit replay in ROOT whenever full git history is available locally
    if (ROOT / ".git").exists():
        has_commit = subprocess.run(
            [git_bin, "cat-file", "-e", f"{commit_sha}~1^{{commit}}"],
            cwd=ROOT,
            capture_output=True,
            check=False,
        )
        if has_commit.returncode == 0:
            live_selected = resolve_release_packages_from_git(
                ROOT,
                base_ref=f"{commit_sha}~1",
                head_ref=commit_sha,
            )
            assert live_selected == expected


@pytest.mark.skipif(shutil.which("git") is None, reason="Git is required for repository fixtures")
def test_cli_root_commit_shallow_failure_and_malformed_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    git_bin = shutil.which("git")
    assert git_bin is not None

    repo_dir = tmp_path / "root_repo"
    repo_dir.mkdir()
    (repo_dir / "packages" / "core").mkdir(parents=True)
    (repo_dir / "packages" / "core" / "pyproject.toml").write_text(
        '[project]\nname = "imednet"\nversion = "1.0.0"\n',
        encoding="utf-8",
    )
    (repo_dir / ".release-please-manifest.json").write_text(
        '{"packages/core": "1.0.0"}\n',
        encoding="utf-8",
    )

    subprocess.run([git_bin, "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        [git_bin, "config", "user.email", "test@example.com"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [git_bin, "config", "user.name", "test"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run([git_bin, "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        [git_bin, "commit", "-m", "chore: initial release"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )

    # Genuine non-shallow root commit treats missing HEAD~1 as empty base manifest
    rc = main(["--repo-root", str(repo_dir)])
    assert rc == 0
    assert json.loads(capsys.readouterr().out.strip()) == ["core"]

    # Second commit with malformed manifest raises ValueError
    (repo_dir / ".release-please-manifest.json").write_text("{not-json\n", encoding="utf-8")
    subprocess.run([git_bin, "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        [git_bin, "commit", "-m", "broken"], cwd=repo_dir, check=True, capture_output=True
    )

    with pytest.raises(ValueError, match="Invalid JSON"):
        load_manifest_at_ref("HEAD", repo_dir)

    # CLI execution via subprocess outputs compact JSON
    valid_repo = tmp_path / "valid_cli_repo"
    valid_repo.mkdir()
    (valid_repo / "packages" / "core").mkdir(parents=True)
    (valid_repo / "packages" / "core" / "pyproject.toml").write_text(
        '[project]\nname = "imednet"\nversion = "1.0.1"\n',
        encoding="utf-8",
    )
    subprocess.run([git_bin, "init", "-b", "main"], cwd=valid_repo, check=True, capture_output=True)
    subprocess.run(
        [git_bin, "config", "user.email", "test@example.com"],
        cwd=valid_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [git_bin, "config", "user.name", "test"],
        cwd=valid_repo,
        check=True,
        capture_output=True,
    )
    (valid_repo / ".release-please-manifest.json").write_text(
        '{"packages/core": "1.0.0"}\n', encoding="utf-8"
    )
    subprocess.run([git_bin, "add", "."], cwd=valid_repo, check=True, capture_output=True)
    subprocess.run(
        [git_bin, "commit", "-m", "v1.0.0"], cwd=valid_repo, check=True, capture_output=True
    )
    (valid_repo / ".release-please-manifest.json").write_text(
        '{"packages/core": "1.0.0"}\n', encoding="utf-8"
    )
    (valid_repo / "uv.lock").write_text("version = 2\n", encoding="utf-8")
    subprocess.run([git_bin, "add", "."], cwd=valid_repo, check=True, capture_output=True)
    subprocess.run(
        [git_bin, "commit", "-m", "lockfile only"],
        cwd=valid_repo,
        check=True,
        capture_output=True,
    )

    cli_proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "release_plan.py"), "--repo-root", str(valid_repo)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert cli_proc.stdout.strip() == "[]"

    # Shallow fetch-depth=1 clone must fail closed when HEAD~1 is unavailable
    shallow_dir = tmp_path / "shallow_clone"
    subprocess.run(
        [git_bin, "clone", "--depth", "1", f"file://{valid_repo}", str(shallow_dir)],
        check=True,
        capture_output=True,
    )
    with pytest.raises(RuntimeError, match="fetch-depth >= 2"):
        resolve_release_packages_from_git(shallow_dir)


@pytest.mark.parametrize(
    "paths_released,expected",
    [
        ([], []),
        (["packages/core"], ["core"]),
        (
            ["packages/providers-airflow", "./packages/core/", r"packages\plugins-tui"],
            ["core", "plugins-tui", "providers-airflow"],
        ),
        (
            ["packages/plugins-workflows", "packages/plugins-workflows"],
            ["plugins-workflows"],
        ),
        (
            [
                "packages/plugins-tui",
                "packages/plugins-sinks",
                "packages/plugins-workflows",
                "packages/providers-airflow",
                "packages/core",
            ],
            ACTIVE_WORKSPACE_PACKAGES,
        ),
    ],
)
def test_plan_release_packages_from_paths_resolves_deterministically(
    paths_released: list[str],
    expected: list[str],
) -> None:
    assert plan_release_packages_from_paths(paths_released, ACTIVE_WORKSPACE_PACKAGES) == expected


@pytest.mark.parametrize(
    "bad_paths",
    [
        ["packages/unknown"],
        ["packages/plugins-streamlit"],
        ["."],
        [""],
        ["packages/core/subdir"],
        ["../packages/core"],
        ["packages/.."],
        ["core"],
    ],
)
def test_plan_release_packages_from_paths_rejects_invalid_or_unknown_paths(
    bad_paths: list[str],
) -> None:
    with pytest.raises(ValueError, match="Invalid or unknown released package path"):
        plan_release_packages_from_paths(bad_paths, ACTIVE_WORKSPACE_PACKAGES)


def test_resolve_release_packages_from_paths_and_cli(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert resolve_release_packages_from_paths(
        '["packages/plugins-tui","packages/core"]', ROOT
    ) == [
        "core",
        "plugins-tui",
    ]
    assert resolve_release_packages_from_paths("[]", ROOT) == []

    for bad_json, match in (
        ("", "JSON array"),
        ("   ", "JSON array"),
        ("{not-json", "Invalid JSON"),
        ('{"packages/core": "1.0.0"}', "Expected JSON array"),
        ("[123]", "must be strings"),
        ('["packages/does-not-exist"]', "Invalid or unknown released package path"),
    ):
        with pytest.raises(ValueError, match=match):
            resolve_release_packages_from_paths(bad_json, ROOT)

    rc = main(["--repo-root", str(ROOT), "--paths-released", '["packages/plugins-sinks"]'])
    assert rc == 0
    assert json.loads(capsys.readouterr().out.strip()) == ["plugins-sinks"]

    cli_proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "release_plan.py"),
            "--repo-root",
            str(ROOT),
            "--paths-released",
            '["packages/providers-airflow", "packages/core"]',
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(cli_proc.stdout.strip()) == ["core", "providers-airflow"]
