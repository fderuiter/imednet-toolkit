"""Unit tests for release workflow trigger matching and package dispatch."""

import base64
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import tomllib
from pathlib import Path

import pytest
import yaml
from scripts.validate_package_consumption import has_pinned_hatchling_bounds

sys.path.append(str(Path(__file__).resolve().parents[2] / "scripts"))
import tighten_dependencies as td

ROOT = Path(__file__).resolve().parents[2]
RELEASE_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "release.yml"
RELEASE_PLEASE_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "release-please.yml"
PYPI_PARITY_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "pypi-parity.yml"
CI_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "ci.yml"
MAIN_ASSURANCE_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "main-assurance.yml"
PRE_COMMIT_AUTOUPDATE_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "pre-commit-autoupdate.yml"
DEPENDABOT_CONFIG_PATH = ROOT / ".github" / "dependabot.yml"
PRE_COMMIT_CONFIG_PATH = ROOT / ".pre-commit-config.yaml"
MANIFEST_PATH = ROOT / ".release-please-manifest.json"
RELEASE_PLEASE_CONFIG_PATH = ROOT / "release-please-config.json"
RELEASE_APP_WIZARD_PATH = ROOT / "scripts" / "wizards" / "setup-release-please-app.sh"
PYPI_WIZARD_PATH = ROOT / "scripts" / "wizards" / "setup-pypi-oidc.sh"
CONTRIBUTING_PATH = ROOT / "CONTRIBUTING.md"
SHA_PINNED_ACTION_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}$")
COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


@pytest.fixture
def release_workflow() -> dict:
    source = RELEASE_WORKFLOW_PATH.read_text(encoding="utf-8")
    return yaml.load(source, Loader=yaml.BaseLoader)


@pytest.fixture
def release_please_workflow() -> dict:
    source = RELEASE_PLEASE_WORKFLOW_PATH.read_text(encoding="utf-8")
    return yaml.load(source, Loader=yaml.BaseLoader)


@pytest.fixture
def pypi_parity_workflow() -> dict:
    source = PYPI_PARITY_WORKFLOW_PATH.read_text(encoding="utf-8")
    return yaml.load(source, Loader=yaml.BaseLoader)


@pytest.fixture
def determine_packages_script(release_workflow: dict) -> str:
    steps = release_workflow["jobs"]["plan"]["steps"]
    step = next(s for s in steps if s.get("id") == "determine-packages")
    return step["run"]


def test_release_workflow_triggers_and_concurrency(release_workflow: dict) -> None:
    """Verify release.yml triggers only on workflow_dispatch with workflow-wide concurrency."""
    on_cfg = release_workflow["on"]
    assert "push" not in on_cfg
    assert "workflow_call" not in on_cfg
    assert list(on_cfg) == ["workflow_dispatch"]
    dispatch_inputs = on_cfg["workflow_dispatch"]["inputs"]
    packages_input = dispatch_inputs["packages"]
    assert packages_input["required"] == "false"
    assert packages_input["type"] == "string"
    assert packages_input["default"] == ""
    paths_input = dispatch_inputs["paths_released"]
    assert paths_input["required"] == "false"
    assert paths_input["type"] == "string"
    assert paths_input["default"] == ""
    release_ref_input = dispatch_inputs["release_ref"]
    assert release_ref_input["required"] == "false"
    assert release_ref_input["type"] == "string"
    assert release_ref_input["default"] == ""

    concurrency = release_workflow.get("concurrency")
    assert concurrency == {
        "group": "${{ github.workflow }}",
        "cancel-in-progress": "false",
    }


def test_release_workflow_permissions(release_workflow: dict) -> None:
    """Verify top-level permissions are empty and job-level permissions are least-privilege."""
    assert release_workflow.get("permissions") == {}
    jobs = release_workflow["jobs"]
    assert jobs["plan"]["permissions"] == {"contents": "read"}
    assert jobs["build"]["permissions"] == {"contents": "read"}
    assert jobs["verify-quality"]["permissions"] == {"contents": "read"}
    assert "verify-test" not in jobs
    assert jobs["verify-test-core"]["permissions"] == {"contents": "read"}
    assert jobs["verify-core-coverage"]["permissions"] == {"contents": "read"}
    assert jobs["verify-test-plugins"]["permissions"] == {"contents": "read"}
    assert jobs["verify-contracts"]["permissions"] == {"contents": "read"}
    assert jobs["verify-consumption"]["permissions"] == {"contents": "read"}
    assert jobs["verify"]["permissions"] == {}
    for publish_job_id in ("publish-companions", "publish-core"):
        assert jobs[publish_job_id]["permissions"] == {
            "id-token": "write",
            "attestations": "write",
            "contents": "read",
        }
        assert jobs[publish_job_id]["permissions"].get("contents") != "write"
        assert jobs[publish_job_id]["environment"] == "pypi"
    assert jobs["publish-companions"]["needs"] == ["plan", "build", "verify"]
    assert jobs["publish-core"]["needs"] == ["plan", "build", "verify", "publish-companions"]
    assert jobs["release-assets"]["permissions"] == {"contents": "write"}
    assert "environment" not in jobs["release-assets"]
    assert jobs["release-assets"]["needs"] == ["plan", "publish-companions", "publish-core"]
    assert jobs["verify-pypi-parity"]["permissions"] == {"contents": "read"}
    assert "environment" not in jobs["verify-pypi-parity"]
    assert jobs["verify-pypi-parity"]["needs"] == ["plan", "publish-companions", "publish-core"]


def _eval_release_plan_if(
    expr: str,
    *,
    repository: str = "fderuiter/imednet-toolkit",
    is_fork: bool = False,
    ref: str = "refs/heads/main",
    event_name: str = "workflow_dispatch",
    paths_released: str = "",
) -> bool:
    """Evaluate the boolean guard in release.yml jobs.plan.if against simulated event contexts."""
    repo_ok = repository == "fderuiter/imednet-toolkit" or not is_fork
    assert "github.repository == 'fderuiter/imednet-toolkit'" in expr
    assert "!github.event.repository.fork" in expr
    assert "github.event_name != 'workflow_dispatch'" not in expr
    assert "github.event_name == 'workflow_dispatch'" in expr
    assert "github.ref == 'refs/heads/main'" in expr
    assert "inputs.paths_released == ''" in expr
    assert "chore: release main" not in expr
    assert "head_commit.message" not in expr
    assert "startsWith(github.ref, 'refs/tags/')" in expr
    is_release_tag = ref.startswith("refs/tags/")
    is_allowed_dispatch = event_name == "workflow_dispatch" and (
        ref == "refs/heads/main" or (is_release_tag and paths_released == "")
    )
    return repo_ok and is_allowed_dispatch


def test_release_plan_guard_restricts_workflow_dispatch_refs_and_paths_released(
    release_workflow: dict,
) -> None:
    """Verify plan.if allows workflow_dispatch on main (with/without paths_released) and tags without paths_released."""
    plan_if = " ".join(str(release_workflow["jobs"]["plan"]["if"]).split())
    assert _eval_release_plan_if(
        plan_if,
        ref="refs/heads/main",
        event_name="workflow_dispatch",
        paths_released='["packages/core"]',
    )
    assert _eval_release_plan_if(
        plan_if,
        ref="refs/heads/main",
        event_name="workflow_dispatch",
        paths_released='["packages/core","packages/plugins-tui"]',
    )
    assert not _eval_release_plan_if(
        plan_if,
        ref="refs/heads/main",
        event_name="push",
        paths_released='["packages/core"]',
    )
    assert not _eval_release_plan_if(
        plan_if,
        ref="refs/heads/main",
        event_name="workflow_call",
        paths_released='["packages/core"]',
    )
    assert not _eval_release_plan_if(
        plan_if,
        ref="refs/tags/imednet-tui-v1.0.0",
        event_name="workflow_dispatch",
        paths_released='["packages/plugins-tui"]',
    )
    assert not _eval_release_plan_if(
        plan_if,
        ref="refs/tags/v1.2.0",
        event_name="workflow_dispatch",
        paths_released='["packages/core"]',
    )
    assert _eval_release_plan_if(
        plan_if, ref="refs/heads/main", event_name="workflow_dispatch", paths_released=""
    )
    assert _eval_release_plan_if(
        plan_if, ref="refs/tags/imednet-v1.2.0", event_name="workflow_dispatch", paths_released=""
    )
    assert _eval_release_plan_if(
        plan_if,
        ref="refs/tags/imednet-tui-v1.0.0",
        event_name="workflow_dispatch",
        paths_released="",
    )
    assert _eval_release_plan_if(
        plan_if, ref="refs/tags/v1.2.0", event_name="workflow_dispatch", paths_released=""
    )
    assert not _eval_release_plan_if(
        plan_if, ref="refs/heads/feature-branch", event_name="workflow_dispatch", paths_released=""
    )
    assert not _eval_release_plan_if(
        plan_if,
        ref="refs/heads/feature-branch",
        event_name="workflow_dispatch",
        paths_released='["packages/core"]',
    )
    assert _eval_release_plan_if(
        plan_if,
        ref="refs/tags/future-distribution-v1.0.0",
        event_name="workflow_dispatch",
        paths_released="",
    )
    assert not _eval_release_plan_if(
        plan_if,
        repository="fork-owner/imednet-toolkit",
        is_fork=True,
        ref="refs/tags/imednet-v1.2.0",
        event_name="workflow_dispatch",
        paths_released="",
    )
    assert not _eval_release_plan_if(
        plan_if,
        repository="fork-owner/imednet-toolkit",
        is_fork=True,
        ref="refs/heads/main",
        event_name="workflow_dispatch",
        paths_released='["packages/core"]',
    )


def _run_determine_packages(
    script: str,
    github_ref: str,
    tmp_path: Path,
    cwd: Path | None = None,
    *,
    paths_released: str | None = None,
    event_name: str | None = None,
) -> list[str]:
    output_file = tmp_path / "github_output"
    output_file.write_text("", encoding="utf-8")

    python_bin_dir = str(Path(sys.executable).resolve().parent)
    env = {
        **os.environ,
        "PATH": f"{python_bin_dir}:{os.environ.get('PATH', '')}",
        "GITHUB_REF": github_ref,
        "GITHUB_OUTPUT": str(output_file),
    }
    if paths_released is not None:
        env["PATHS_RELEASED"] = paths_released
    if event_name is not None:
        env["GITHUB_EVENT_NAME"] = event_name

    subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=cwd or tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )

    content = output_file.read_text(encoding="utf-8")
    for line in content.splitlines():
        if line.startswith("packages="):
            return json.loads(line[len("packages=") :])
    raise ValueError(f"packages output not found in {output_file}: {content}")


@pytest.mark.skipif(shutil.which("bash") is None, reason="Bash is required for script execution")
@pytest.mark.parametrize(
    "github_ref,expected_packages",
    [
        ("refs/tags/imednet-tui-v1.0.0", ["plugins-tui"]),
        ("refs/tags/imednet-tui-v2.3.4", ["plugins-tui"]),
        ("refs/tags/imednet-v1.1.0", ["core"]),
        ("refs/tags/imednet-workflows-v1.1.0", ["plugins-workflows"]),
        ("refs/tags/apache-airflow-providers-imednet-v1.1.0", ["providers-airflow"]),
        ("refs/tags/imednet-plugins-sinks-v1.0.1", ["plugins-sinks"]),
        (
            "refs/tags/v1.0.0",
            ["core", "plugins-sinks", "plugins-tui", "plugins-workflows", "providers-airflow"],
        ),
    ],
)
def test_tag_and_fallback_package_resolution(
    determine_packages_script: str, tmp_path: Path, github_ref: str, expected_packages: list[str]
) -> None:
    """Verify that tag resolution and fallback resolution output expected packages."""
    packages = _run_determine_packages(determine_packages_script, github_ref, tmp_path, cwd=ROOT)
    assert packages == expected_packages


def test_manual_release_discovers_new_package_from_metadata(tmp_path: Path) -> None:
    from scripts.release_plan import resolve_dispatch_packages

    directory = tmp_path / "packages" / "future"
    directory.mkdir(parents=True)
    (directory / "pyproject.toml").write_text(
        '[project]\nname = "future-distribution"\nversion = "1.0.0"\n', encoding="utf-8"
    )
    (tmp_path / "release-please-config.json").write_text(
        json.dumps({"packages": {"packages/future": {"package-name": "future-distribution"}}}),
        encoding="utf-8",
    )

    assert resolve_dispatch_packages("refs/heads/main", "", tmp_path) == ["future"]
    assert resolve_dispatch_packages("refs/heads/main", "future", tmp_path) == ["future"]
    assert resolve_dispatch_packages("refs/tags/future-distribution-v1.0.0", "", tmp_path) == [
        "future"
    ]
    with pytest.raises(ValueError, match="Unknown or ambiguous release tag"):
        resolve_dispatch_packages("refs/tags/custom-tag", "", tmp_path)


@pytest.mark.skipif(shutil.which("bash") is None, reason="Bash is required for script execution")
def test_main_branch_empty_paths_released_emits_empty_array(
    determine_packages_script: str,
    tmp_path: Path,
) -> None:
    """Verify refs/heads/main emits [] when paths_released is an empty JSON array."""
    packages = _run_determine_packages(
        determine_packages_script,
        "refs/heads/main",
        tmp_path,
        cwd=ROOT,
        paths_released="[]",
        event_name="workflow_dispatch",
    )
    assert packages == []


@pytest.mark.skipif(shutil.which("bash") is None, reason="Bash is required for script execution")
@pytest.mark.parametrize(
    "paths_released,expected_packages",
    [
        ('["packages/core"]', ["core"]),
        ('["packages/plugins-tui"]', ["plugins-tui"]),
        (
            '["packages/providers-airflow", "packages/core", "packages/plugins-workflows"]',
            ["core", "plugins-workflows", "providers-airflow"],
        ),
        (
            '["packages/plugins-tui", "packages/plugins-sinks", "packages/plugins-workflows", '
            '"packages/providers-airflow", "packages/core"]',
            ["core", "plugins-sinks", "plugins-tui", "plugins-workflows", "providers-airflow"],
        ),
    ],
)
def test_main_branch_workflow_dispatch_maps_paths_released_to_active_packages(
    determine_packages_script: str,
    tmp_path: Path,
    paths_released: str,
    expected_packages: list[str],
) -> None:
    """Verify refs/heads/main maps workflow_dispatch paths_released directly to active workspace packages."""
    packages = _run_determine_packages(
        determine_packages_script,
        "refs/heads/main",
        tmp_path,
        cwd=ROOT,
        paths_released=paths_released,
        event_name="workflow_dispatch",
    )
    assert packages == expected_packages


@pytest.mark.skipif(shutil.which("bash") is None, reason="Bash is required for script execution")
@pytest.mark.parametrize(
    "github_ref,invalid_paths_released",
    [
        ("refs/heads/main", "   "),
        ("refs/heads/main", "{invalid-json"),
        ("refs/heads/main", '["packages/unknown"]'),
        ("refs/heads/main", '["packages/plugins-streamlit"]'),
        ("refs/heads/main", '["."]'),
        ("refs/tags/imednet-v1.2.0", '["packages/core"]'),
    ],
)
def test_workflow_dispatch_rejects_invalid_paths_released(
    determine_packages_script: str,
    tmp_path: Path,
    github_ref: str,
    invalid_paths_released: str,
) -> None:
    """Verify invalid, unknown, or non-main paths_released values fail closed in plan."""
    output_file = tmp_path / "github_output"
    output_file.write_text("", encoding="utf-8")
    python_bin_dir = str(Path(sys.executable).resolve().parent)
    res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", determine_packages_script],
        cwd=ROOT,
        env={
            **os.environ,
            "PATH": f"{python_bin_dir}:{os.environ.get('PATH', '')}",
            "GITHUB_REF": github_ref,
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "PATHS_RELEASED": invalid_paths_released,
            "GITHUB_OUTPUT": str(output_file),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0


def test_release_workflow_checkout_and_skip_conditions(release_workflow: dict) -> None:
    """Verify plan checkout uses persist-credentials: false, has verify-releases gate, and build/publish skip on []."""
    plan_steps = release_workflow["jobs"]["plan"]["steps"]
    checkout_step = next(
        s for s in plan_steps if str(s.get("uses", "")).startswith("actions/checkout@")
    )
    assert checkout_step["with"]["persist-credentials"] == "false"
    assert "fetch-depth" not in checkout_step["with"]

    step_ids = [s.get("id") for s in plan_steps]
    assert step_ids.index("determine-packages") < step_ids.index("verify-releases")
    verify_step = next(s for s in plan_steps if s.get("id") == "verify-releases")
    assert verify_step["if"] == "steps.determine-packages.outputs.packages != '[]'"
    assert verify_step["env"] == {
        "GH_TOKEN": "${{ github.token }}",
        "PACKAGES_JSON": "${{ steps.determine-packages.outputs.packages }}",
    }

    assert release_workflow["jobs"]["build"]["if"] == "needs.plan.outputs.packages != '[]'"
    assert (
        release_workflow["jobs"]["publish-companions"]["if"]
        == "needs.plan.outputs.companion_packages != '[]'"
    )
    assert release_workflow["jobs"]["publish-core"]["needs"] == [
        "plan",
        "build",
        "verify",
        "publish-companions",
    ]
    publish_core_if = " ".join(str(release_workflow["jobs"]["publish-core"]["if"]).split())
    assert publish_core_if == (
        "always() && !cancelled() && "
        "needs.plan.result == 'success' && "
        "needs.build.result == 'success' && "
        "needs.verify.result == 'success' && "
        "needs.plan.outputs.core_in_packages == 'true'"
    )
    assert "needs.publish-companions.result" not in publish_core_if


@pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("jq") is None,
    reason="Bash and jq are required for pre-publish release existence verification",
)
def test_plan_verify_github_releases_exist_blocks_publish_when_missing(
    release_workflow: dict,
    tmp_path: Path,
) -> None:
    """Verify plan checks all planned GitHub Releases exist before downstream build/publish can start."""
    plan_steps = release_workflow["jobs"]["plan"]["steps"]
    verify_step = next(s for s in plan_steps if s.get("id") == "verify-releases")

    core_ver = tomllib.loads(
        (ROOT / "packages" / "core" / "pyproject.toml").read_text(encoding="utf-8")
    )["project"]["version"]
    tui_ver = tomllib.loads(
        (ROOT / "packages" / "plugins-tui" / "pyproject.toml").read_text(encoding="utf-8")
    )["project"]["version"]
    core_tag = f"imednet-v{core_ver}"
    tui_tag = f"imednet-tui-v{tui_ver}"

    bin_dir = tmp_path / "gh_bin"
    bin_dir.mkdir()
    checked_tags_file = tmp_path / "checked_tags.jsonl"
    stub_gh = bin_dir / "gh"
    stub_gh.write_text(
        f"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
if args[:2] == ["release", "view"]:
    tag = args[2]
    with open({str(checked_tags_file)!r}, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(tag) + "\\n")
    if os.environ.get("MISSING_TAG") == tag:
        sys.exit(1)
    if tag in {{{core_tag!r}, {tui_tag!r}}}:
        print(json.dumps({{"tagName": tag}}))
        sys.exit(0)
sys.exit(1)
""",
        encoding="utf-8",
    )
    stub_gh.chmod(0o755)

    base_env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "GH_TOKEN": "ephemeral-token",
        "GITHUB_REPOSITORY": "fderuiter/imednet-toolkit",
        "PACKAGES_JSON": '["core", "plugins-tui"]',
    }

    ok = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", verify_step["run"]],
        cwd=ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert f"Confirmed GitHub Release exists: {core_tag}" in ok.stdout
    assert f"Confirmed GitHub Release exists: {tui_tag}" in ok.stdout
    checked = [
        json.loads(line) for line in checked_tags_file.read_text(encoding="utf-8").splitlines()
    ]
    assert checked == [core_tag, tui_tag]

    # Missing release fails plan immediately so publish cannot start
    missing = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", verify_step["run"]],
        cwd=ROOT,
        env={**base_env, "MISSING_TAG": tui_tag},
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing.returncode != 0
    assert tui_tag in missing.stderr


def test_fallback_package_list_matches_workspace() -> None:
    """Verify that the 5-package fallback set matches all workspace package directories."""
    packages_dir = ROOT / "packages"
    workspace_dirs = {
        p.name for p in packages_dir.iterdir() if p.is_dir() and (p / "pyproject.toml").exists()
    }
    expected_fallback = {
        "core",
        "plugins-workflows",
        "providers-airflow",
        "plugins-sinks",
        "plugins-tui",
    }
    assert workspace_dirs == expected_fallback


def test_release_please_concurrency(release_please_workflow: dict) -> None:
    """Verify release-please.yml serializes main runs with cancel-in-progress: false and supports workflow_dispatch."""
    concurrency = release_please_workflow.get("concurrency")
    assert isinstance(concurrency, dict)
    assert concurrency.get("group") == "${{ github.workflow }}-${{ github.ref }}"
    assert concurrency.get("cancel-in-progress") == "false"

    on_cfg = release_please_workflow["on"]
    assert "workflow_dispatch" in on_cfg

    push_cfg = on_cfg["push"]
    paths_ignore = push_cfg.get("paths-ignore", [])
    assert "!packages/*/README.md" in paths_ignore
    assert "!packages/*/src/**/*.md" in paths_ignore


def test_release_please_permissions_and_app_token_scoping(
    release_please_workflow: dict,
    tmp_path: Path,
) -> None:
    """Require App authentication for release writes on main and least-privilege workflow_dispatch handoff."""
    raw_source = RELEASE_PLEASE_WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "secrets.GITHUB_TOKEN" not in raw_source
    assert "RELEASE_PLEASE_APP_ID" not in raw_source

    assert release_please_workflow.get("permissions") == {}
    job = release_please_workflow["jobs"]["release-please"]
    assert job["if"] == "${{ github.ref == 'refs/heads/main' }}"
    assert job["environment"] == "release-please"
    assert job["permissions"] == {"contents": "read"}
    assert "github.token" not in str(job)

    steps = job["steps"]
    for step in steps:
        assert "continue-on-error" not in step, (
            f"Step '{step.get('name')}' must not set continue-on-error"
        )
        if "uses" in step:
            assert SHA_PINNED_ACTION_RE.match(step["uses"]), (
                f"Action '{step['uses']}' must be pinned to a 40-char commit SHA"
            )

    step_ids = [s.get("id") for s in steps]
    assert step_ids.index("check-app-creds") < step_ids.index("app-token")

    check_step = next(s for s in steps if s.get("id") == "check-app-creds")
    assert check_step["env"] == {
        "APP_CLIENT_ID": "${{ secrets.RELEASE_PLEASE_CLIENT_ID }}",
        "APP_PRIVATE_KEY": "${{ secrets.RELEASE_PLEASE_PRIVATE_KEY }}",
    }
    assert "${{" not in check_step["run"]

    if shutil.which("bash") is not None:
        for client_id, private_key, expected in (
            ("Iv23liExampleClientId", "test-key-material", 0),
            ("", "test-key-material", 1),
            ("Iv23liExampleClientId", "", 1),
            ("", "", 1),
            ("   ", "test-key-material", 1),
        ):
            result = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", check_step["run"]],
                env={**os.environ, "APP_CLIENT_ID": client_id, "APP_PRIVATE_KEY": private_key},
                capture_output=True,
                text=True,
                check=False,
            )
            assert result.returncode == expected
            if expected:
                assert "::error::" in result.stdout
                assert "test-key-material" not in result.stdout + result.stderr

    token_step = next(s for s in steps if s.get("id") == "app-token")
    assert "if" not in token_step
    assert token_step["uses"].startswith("actions/create-github-app-token@")
    token_with = token_step["with"]
    assert "app-id" not in token_with
    assert token_with["client-id"] == "${{ secrets.RELEASE_PLEASE_CLIENT_ID }}"
    assert token_with["private-key"] == "${{ secrets.RELEASE_PLEASE_PRIVATE_KEY }}"
    assert token_with["repositories"] == "${{ github.event.repository.name }}"

    permission_inputs = {k: v for k, v in token_with.items() if k.startswith("permission-")}
    assert permission_inputs == {
        "permission-contents": "write",
        "permission-issues": "write",
        "permission-pull-requests": "write",
    }

    expected_token_expr = "${{ steps.app-token.outputs.token }}"
    release_step = next(s for s in steps if s.get("id") == "release")
    assert release_step["uses"].startswith("googleapis/release-please-action@")
    assert release_step["with"]["token"] == expected_token_expr

    checkout_step = next(s for s in steps if s.get("id") == "checkout-release-pr")
    assert checkout_step["uses"].startswith("actions/checkout@")
    assert checkout_step["with"]["token"] == expected_token_expr
    assert checkout_step["with"]["persist-credentials"] == "false"
    assert checkout_step["with"]["fetch-depth"] == "0"
    assert checkout_step["with"]["ref"] == "release-please--branches--main"

    assert job["outputs"] == {
        "paths_released": (
            "${{ steps.recover-release.outputs.paths_released || steps.release.outputs.paths_released }}"
        ),
        "release_ref": (
            "${{ steps.resolve-release-ref.outputs.release_ref || steps.recover-release.outputs.release_ref }}"
        ),
    }

    release_job = release_please_workflow["jobs"]["release"]
    assert release_job["needs"] == "release-please"
    assert release_job["if"] == (
        "${{ needs.release-please.outputs.release_ref != '' && needs.release-please.outputs.paths_released != '' }}"
    )
    assert release_job["runs-on"] == "ubuntu-latest"
    assert release_job["timeout-minutes"] == "5"
    assert "uses" not in release_job
    assert "with" not in release_job
    assert release_job["permissions"] == {"actions": "write"}
    assert "id-token" not in release_job["permissions"]
    assert "attestations" not in release_job["permissions"]
    assert "contents" not in release_job["permissions"]
    assert "secrets" not in release_job
    assert "app-token" not in str(job["outputs"])
    assert "app-token" not in str(release_job)

    release_steps = release_job["steps"]
    assert len(release_steps) == 1
    dispatch_step = release_steps[0]
    assert dispatch_step["id"] == "dispatch-release"
    assert dispatch_step["env"] == {
        "GH_TOKEN": "${{ github.token }}",
        "PATHS_RELEASED": "${{ needs.release-please.outputs.paths_released }}",
        "RELEASE_REF": "${{ needs.release-please.outputs.release_ref }}",
    }
    assert "${{" not in dispatch_step["run"]
    assert "gh workflow run release.yml" in dispatch_step["run"]

    if shutil.which("bash") is not None:
        bin_dir = tmp_path / "dispatch_gh_bin"
        bin_dir.mkdir()
        captured_args = tmp_path / "gh_args.json"
        stub_gh = bin_dir / "gh"
        stub_gh.write_text(
            f"""#!/usr/bin/env python3
import json, os, sys
with open({str(captured_args)!r}, "w", encoding="utf-8") as fh:
    json.dump({{"argv": sys.argv[1:], "gh_token": os.environ.get("GH_TOKEN")}}, fh)
""",
            encoding="utf-8",
        )
        stub_gh.chmod(0o755)
        fake_sha = "0" * 40
        subprocess.run(
            ["bash", "-euo", "pipefail", "-c", dispatch_step["run"]],
            env={
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "GH_TOKEN": "ephemeral-github-token",
                "GITHUB_REPOSITORY": "fderuiter/imednet-toolkit",
                "PATHS_RELEASED": '["packages/core","packages/plugins-tui"]',
                "RELEASE_REF": fake_sha,
            },
            capture_output=True,
            text=True,
            check=True,
        )
        recorded = json.loads(captured_args.read_text(encoding="utf-8"))
        assert recorded["gh_token"] == "ephemeral-github-token"
        assert recorded["argv"] == [
            "workflow",
            "run",
            "release.yml",
            "--repo",
            "fderuiter/imednet-toolkit",
            "--ref",
            "main",
            "-f",
            'paths_released=["packages/core","packages/plugins-tui"]',
            "-f",
            f"release_ref={fake_sha}",
        ]


def test_release_please_setup_uv_matches_main_workflow(
    release_please_workflow: dict,
) -> None:
    """Verify release-please.yml uses SHA-pinned astral-sh/setup-uv matching setup-workspace without pip."""
    action = yaml.load(
        (ROOT / ".github/actions/setup-workspace/action.yml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )
    action_uv_steps = [
        step
        for step in action["runs"]["steps"]
        if str(step.get("uses", "")).startswith("astral-sh/setup-uv@")
    ]
    assert action_uv_steps, "Expected astral-sh/setup-uv in setup-workspace action.yml"
    expected_setup_uv = action_uv_steps[0]["uses"]

    steps = release_please_workflow["jobs"]["release-please"]["steps"]
    uv_steps = [s for s in steps if str(s.get("uses", "")).startswith("astral-sh/setup-uv@")]
    assert len(uv_steps) == 1
    assert uv_steps[0]["uses"] == expected_setup_uv
    assert uv_steps[0]["with"]["enable-cache"] == "false"

    for step in steps:
        run_cmd = step.get("run", "")
        assert "pip install" not in run_cmd


@pytest.mark.skipif(shutil.which("bash") is None, reason="Bash is required for script execution")
def test_release_please_lockfile_push_credential_redaction(
    release_please_workflow: dict, tmp_path: Path
) -> None:
    """Verify Update uv lockfile pushes via transient GIT_CONFIG_COUNT headers without leaking tokens."""
    steps = release_please_workflow["jobs"]["release-please"]["steps"]
    lock_step = next(s for s in steps if s.get("name") == "Update uv lockfile")
    script = lock_step["run"]

    assert lock_step["env"] == {"RELEASE_TOKEN": "${{ steps.app-token.outputs.token }}"}
    assert "GH_TOKEN" not in script
    assert "https://" not in script
    assert "@github.com" not in script
    assert " -c " not in script
    assert "GIT_CONFIG_COUNT" in script
    assert "--force-with-lease" in script

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    real_git = shutil.which("git") or "/usr/bin/git"
    subprocess.run([real_git, "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        [real_git, "config", "user.email", "init@example.com"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [real_git, "config", "user.name", "init"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [real_git, "remote", "add", "origin", "https://github.com/fderuiter/imednet-toolkit.git"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    (repo_dir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    subprocess.run([real_git, "add", "uv.lock"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        [real_git, "commit", "-m", "initial"], cwd=repo_dir, check=True, capture_output=True
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    push_capture_file = tmp_path / "push_capture.json"

    stub_uv = bin_dir / "uv"
    stub_uv.write_text(
        '#!/bin/sh\nif [ "$1" = "lock" ]; then\n  printf "version = 2\\n" > uv.lock\n  exit 0\nfi\nexit 1\n',
        encoding="utf-8",
    )
    stub_uv.chmod(0o755)

    stub_git = bin_dir / "git"
    stub_git.write_text(
        f"""#!/usr/bin/env python3
import json, os, subprocess, sys
if len(sys.argv) > 1 and sys.argv[1] == "push":
    with open({str(push_capture_file)!r}, "w", encoding="utf-8") as fh:
        json.dump(
            {{
                "argv": sys.argv[1:],
                "git_config_count": os.environ.get("GIT_CONFIG_COUNT"),
                "git_config_key_0": os.environ.get("GIT_CONFIG_KEY_0"),
                "git_config_value_0": os.environ.get("GIT_CONFIG_VALUE_0"),
            }},
            fh,
        )
    sys.exit(0)
sys.exit(subprocess.call([{real_git!r}, *sys.argv[1:]]))
""",
        encoding="utf-8",
    )
    stub_git.chmod(0o755)

    placeholder_credential = "ghs_unit_test_ephemeral_install_tok"  # pragma: allowlist secret
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "RELEASE_TOKEN": placeholder_credential,
        "GITHUB_SERVER_URL": "https://github.com",
    }
    res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=repo_dir,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )

    assert placeholder_credential not in res.stdout
    assert placeholder_credential not in res.stderr

    git_config_text = (repo_dir / ".git" / "config").read_text(encoding="utf-8")
    assert placeholder_credential not in git_config_text
    assert "extraheader" not in git_config_text.lower()

    captured = json.loads(push_capture_file.read_text(encoding="utf-8"))
    assert captured["argv"] == [
        "push",
        "--force-with-lease",
        "origin",
        "release-please--branches--main",
    ]
    for arg in captured["argv"]:
        assert placeholder_credential not in arg

    expected_b64 = base64.b64encode(
        f"x-access-token:{placeholder_credential}".encode("utf-8")
    ).decode("ascii")
    assert captured["git_config_count"] == "1"
    assert captured["git_config_key_0"] == "http.https://github.com/.extraheader"
    assert captured["git_config_value_0"] == f"AUTHORIZATION: basic {expected_b64}"


@pytest.mark.skipif(shutil.which("bash") is None, reason="Bash is required for script execution")
def test_release_please_lockfile_skips_commit_and_push_when_no_diff(
    release_please_workflow: dict, tmp_path: Path
) -> None:
    """Verify Update uv lockfile logs and skips commit/push when uv.lock is already up to date."""
    steps = release_please_workflow["jobs"]["release-please"]["steps"]
    lock_step = next(s for s in steps if s.get("name") == "Update uv lockfile")
    script = lock_step["run"]

    repo_dir = tmp_path / "repo_nodiff"
    repo_dir.mkdir()
    real_git = shutil.which("git") or "/usr/bin/git"
    for git_args in (
        ("init", "-b", "main"),
        ("config", "user.email", "nodiff@example.com"),
        ("config", "user.name", "nodiff"),
    ):
        subprocess.run([real_git, *git_args], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    subprocess.run([real_git, "add", "uv.lock"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        [real_git, "commit", "-m", "chore: release main"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )

    bin_dir = tmp_path / "bin_nodiff"
    bin_dir.mkdir()
    push_marker = tmp_path / "unexpected_push.txt"
    (bin_dir / "uv").write_text(
        '#!/bin/sh\n[ "$1" = "lock" ] && exit 0\nexit 1\n', encoding="utf-8"
    )
    (bin_dir / "uv").chmod(0o755)
    (bin_dir / "git").write_text(
        f"""#!/usr/bin/env python3
import subprocess, sys
if len(sys.argv) > 1 and sys.argv[1] == "push":
    open({str(push_marker)!r}, "w", encoding="utf-8").write("pushed")
    sys.exit(99)
sys.exit(subprocess.call([{real_git!r}, *sys.argv[1:]]))
""",
        encoding="utf-8",
    )
    (bin_dir / "git").chmod(0o755)

    placeholder_tok = "ghs_unit_test_nodiff_tok"  # pragma: allowlist secret
    res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=repo_dir,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "RELEASE_TOKEN": placeholder_tok,
            "GITHUB_SERVER_URL": "https://github.com",
        },
        capture_output=True,
        text=True,
        check=True,
    )

    assert not push_marker.exists(), "git push must not run when uv.lock has no diff"
    commit_count = subprocess.run(
        [real_git, "rev-list", "--count", "HEAD"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert commit_count == "1", "No fallback commit should be created when uv.lock has no diff"
    assert "uv.lock is already up to date" in res.stdout
    assert placeholder_tok not in res.stdout
    assert placeholder_tok not in res.stderr


def test_release_please_config_declares_uv_lock_toml_updaters() -> None:
    """Verify every release-please package updates its workspace version in /uv.lock via TOML jsonpath."""
    config = json.loads(RELEASE_PLEASE_CONFIG_PATH.read_text(encoding="utf-8"))
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    uv_lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    lock_packages = uv_lock.get("package", [])

    packages_cfg = config["packages"]
    assert packages_cfg, "Expected packages in release-please-config.json"

    for pkg_path, pkg_cfg in packages_cfg.items():
        pkg_name = pkg_cfg["package-name"]
        expected_entry = {
            "type": "toml",
            "path": "/uv.lock",
            "jsonpath": (
                f"$.package[?(@.name=='{pkg_name}' || @.name.value=='{pkg_name}')].version"
            ),
        }
        extra_files = pkg_cfg.get("extra-files", [])
        assert expected_entry in extra_files, (
            f"{pkg_path} is missing expected /uv.lock TOML extra-files entry: {expected_entry}"
        )

        matching_lock_entries = [p for p in lock_packages if p.get("name") == pkg_name]
        assert len(matching_lock_entries) == 1, (
            f"Expected exactly one [[package]] entry for {pkg_name!r} in uv.lock, "
            f"found {len(matching_lock_entries)}"
        )
        assert matching_lock_entries[0].get("version") == manifest[pkg_path], (
            f"uv.lock version for {pkg_name!r} does not match .release-please-manifest.json"
        )

    core_extra_files = packages_cfg["packages/core"].get("extra-files", [])
    assert {
        "type": "generic",
        "path": "/packages/core/src/imednet/__init__.py",
    } in core_extra_files


_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def _parse_semver(version_str: str) -> tuple[int, int, int]:
    match = _SEMVER_RE.fullmatch(version_str.strip())
    assert match is not None, f"Invalid SemVer version string: {version_str!r}"
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _assert_manifest_matches_git_tags(
    manifest: dict[str, str], config: dict, git_tags: set[str]
) -> None:
    packages_cfg = config["packages"]
    for pkg_path, version in manifest.items():
        assert pkg_path in packages_cfg, (
            f"Manifest package {pkg_path} is missing from release-please-config.json"
        )
        pkg_cfg = packages_cfg[pkg_path]
        pkg_name = pkg_cfg["package-name"]
        manifest_ver = _parse_semver(version)

        configured_floor_str = str(pkg_cfg.get("initial-version", "1.0.0"))
        configured_floor = _parse_semver(configured_floor_str)
        assert configured_floor >= (1, 0, 0), (
            f"Package {pkg_path} initial-version {configured_floor_str} drops below 1.0.0 SemVer floor"
        )
        floor_ver = max(configured_floor, (1, 0, 0))
        assert manifest_ver >= floor_ver, (
            f"Manifest package {pkg_path}={version} drops below SemVer floor "
            f"{'.'.join(map(str, floor_ver))}"
        )

        tag_pattern = re.compile(rf"^{re.escape(pkg_name)}-v(\d+\.\d+\.\d+)$")
        matching_tag_versions = [
            _parse_semver(m.group(1))
            for tag in git_tags
            if (m := tag_pattern.fullmatch(tag)) is not None
        ]
        if matching_tag_versions:
            latest_tag_ver = max(matching_tag_versions)
            latest_tag_str = ".".join(map(str, latest_tag_ver))
            assert manifest_ver >= latest_tag_ver, (
                f"Manifest package {pkg_path}={version} regressed below latest Git tag "
                f"{pkg_name}-v{latest_tag_str}"
            )

    unreleased_paths = set(packages_cfg) - set(manifest)
    for pkg_path in unreleased_paths:
        pkg_name = packages_cfg[pkg_path]["package-name"]
        tag_pattern = re.compile(rf"^{re.escape(pkg_name)}-v(\d+\.\d+\.\d+)$")
        matching_tags = sorted(t for t in git_tags if tag_pattern.fullmatch(t))
        assert not matching_tags, (
            f"Unreleased package {pkg_path} omitted from manifest has existing tags: {matching_tags}"
        )


def test_release_please_manifest_and_config_parity(tmp_path: Path) -> None:
    """Verify manifest/config/pyproject parity, SemVer floors, monotonic tags, and wheel tightening across all five packages."""
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    config = json.loads(RELEASE_PLEASE_CONFIG_PATH.read_text(encoding="utf-8"))
    packages_cfg = config["packages"]

    expected_all_packages = {
        "packages/core",
        "packages/providers-airflow",
        "packages/plugins-workflows",
        "packages/plugins-sinks",
        "packages/plugins-tui",
    }
    assert set(packages_cfg) == expected_all_packages
    assert set(manifest) == expected_all_packages
    assert packages_cfg["packages/plugins-tui"].get("initial-version") == "1.0.0"

    for pkg_path, pkg_cfg in packages_cfg.items():
        for extra_entry in pkg_cfg.get("extra-files", []):
            extra_path = extra_entry["path"] if isinstance(extra_entry, dict) else str(extra_entry)
            assert not extra_path.endswith((".js", ".whl")), (
                f"{pkg_path} extra-files must not point generic updater to {extra_path}"
            )

    for pkg_path, manifest_ver in manifest.items():
        pkg_pyproject = tomllib.loads(
            (ROOT / pkg_path / "pyproject.toml").read_text(encoding="utf-8")
        )
        assert pkg_pyproject["project"]["version"] == manifest_ver
        assert _parse_semver(manifest_ver) >= (1, 0, 0)

    internal_pkgs = td.get_internal_packages(MANIFEST_PATH)
    expected_pkg_names = {
        pkg_path: packages_cfg[pkg_path]["package-name"] for pkg_path in expected_all_packages
    }
    assert set(internal_pkgs) == set(expected_pkg_names.values())
    for pkg_path, pkg_name in expected_pkg_names.items():
        manifest_ver = manifest[pkg_path]
        assert internal_pkgs[pkg_name]["version"] == manifest_ver
        assert internal_pkgs[pkg_name]["folder"] == pkg_path
        assert (
            internal_pkgs[pkg_name]["pyproject_path"]
            == MANIFEST_PATH.parent / pkg_path / "pyproject.toml"
        )
        expected_bound = f">={manifest_ver},{td.compute_upper_bound(manifest_ver)}"
        assert td.process_dependency(pkg_name, internal_pkgs) == f"{pkg_name}{expected_bound}"
        assert (
            td.process_dependency(f"{pkg_name}>=1.0.0,<2.0.0", internal_pkgs)
            == f"{pkg_name}{expected_bound}"
        )
        assert (
            td.process_dependency(f"{pkg_name}[cli]>=1.0.0,!=1.0.1,<2.0.0", internal_pkgs)
            == f"{pkg_name}[cli]>={manifest_ver},!=1.0.1,{td.compute_upper_bound(manifest_ver)}"
        )

    # Verify unreleased packages omitted from a manifest remain unconstrained during wheel tightening
    partial_manifest_dir = tmp_path / "repo"
    for pkg_rel in ("packages/core", "packages/plugins-tui"):
        target_toml = partial_manifest_dir / pkg_rel / "pyproject.toml"
        target_toml.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / pkg_rel / "pyproject.toml", target_toml)
    partial_manifest_path = partial_manifest_dir / ".release-please-manifest.json"
    partial_manifest = {"packages/core": manifest["packages/core"]}
    partial_manifest_path.write_text(json.dumps(partial_manifest), encoding="utf-8")
    partial_internal = td.get_internal_packages(partial_manifest_path)
    assert "imednet-tui" not in partial_internal
    assert td.process_dependency("imednet-tui", partial_internal) == "imednet-tui"

    # Passes when tags match manifest versions for all five packages
    exact_tags = {
        f"{packages_cfg[pkg_path]['package-name']}-v{ver}" for pkg_path, ver in manifest.items()
    }
    _assert_manifest_matches_git_tags(manifest, config, exact_tags)

    # Passes for untagged 1.0.0 packages and tagged monotonic Release PR bumps
    prior_tags_with_untagged_tui = {
        "imednet-v1.1.0",
        "apache-airflow-providers-imednet-v1.1.0",
        "imednet-workflows-v1.1.0",
        "imednet-plugins-sinks-v1.0.1",
    }
    _assert_manifest_matches_git_tags(manifest, config, prior_tags_with_untagged_tui)

    unreleased_sub_cfg = {
        "packages": {
            "packages/core": packages_cfg["packages/core"],
            "packages/plugins-tui": packages_cfg["packages/plugins-tui"],
        }
    }
    _assert_manifest_matches_git_tags(
        partial_manifest,
        unreleased_sub_cfg,
        {f"imednet-v{manifest['packages/core']}"},
    )

    # Fails when any manifest version drops below 1.0.0 SemVer floor (e.g. 0.1.0 downgrade)
    downgraded_floor_manifest = {**manifest, "packages/plugins-tui": "0.1.0"}
    with pytest.raises(AssertionError, match="drops below SemVer floor 1.0.0"):
        _assert_manifest_matches_git_tags(
            downgraded_floor_manifest, config, prior_tags_with_untagged_tui
        )

    # Fails when any manifest version drops below an existing <package>-v* Git tag
    regressed_tag_manifest = {**manifest, "packages/core": "1.0.0"}
    with pytest.raises(AssertionError, match="regressed below latest Git tag imednet-v1.1.0"):
        _assert_manifest_matches_git_tags(
            regressed_tag_manifest, config, prior_tags_with_untagged_tui
        )

    # Fails when a package omitted from manifest already has published Git tags
    with pytest.raises(AssertionError, match="omitted from manifest has existing tags"):
        _assert_manifest_matches_git_tags(
            partial_manifest,
            unreleased_sub_cfg,
            {f"imednet-v{manifest['packages/core']}", "imednet-tui-v1.0.0"},
        )

    git_bin = shutil.which("git")
    if git_bin and (ROOT / ".git").exists():
        tag_proc = subprocess.run(
            [git_bin, "tag", "-l"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        live_tags = {line.strip() for line in tag_proc.stdout.splitlines() if line.strip()}
        if live_tags:
            _assert_manifest_matches_git_tags(manifest, config, live_tags)


def test_release_please_app_setup_wizard_and_docs() -> None:
    """Verify setup-release-please-app.sh wizard structure, secret names, and CONTRIBUTING docs."""
    assert RELEASE_APP_WIZARD_PATH.is_file()
    wizard_text = RELEASE_APP_WIZARD_PATH.read_text(encoding="utf-8")
    pypi_wizard_text = PYPI_WIZARD_PATH.read_text(encoding="utf-8")

    stage_vars = re.findall(r"^TOTAL_STAGES=(\d+)", wizard_text, flags=re.MULTILINE)
    stage_calls = re.findall(r'^\s*stage\s+"([^"]+)"', wizard_text, flags=re.MULTILINE)
    assert stage_vars and int(stage_vars[-1]) == len(stage_calls) == 5

    app_open_url = re.search(r"(open_url\(\)\s*\{[\s\S]*?\n\})", wizard_text)
    pypi_open_url = re.search(r"(open_url\(\)\s*\{[\s\S]*?\n\})", pypi_wizard_text)
    assert app_open_url is not None and pypi_open_url is not None
    assert app_open_url.group(1) == pypi_open_url.group(1)

    assert "--env" in wizard_text
    stages_section = wizard_text.split("# STAGES:", maxsplit=1)[1]
    assert "environments/release-please" in stages_section
    assert (
        'set_secret RELEASE_PLEASE_CLIENT_ID "$RELEASE_PLEASE_CLIENT_ID" release-please'
        in stages_section
    )
    assert "RELEASE_PLEASE_APP_ID" not in stages_section
    assert (
        'set_secret RELEASE_PLEASE_PRIVATE_KEY "$RELEASE_PLEASE_PRIVATE_KEY" release-please'
        in stages_section
    )
    assert "gh secret set --env release-please RELEASE_PLEASE_CLIENT_ID" in stages_section
    assert "gh secret set --env release-please RELEASE_PLEASE_PRIVATE_KEY" in stages_section
    assert "Automated Release requires a GitHub App" in stages_section
    assert "write_env " not in stages_section

    if shutil.which("bash") is not None:
        syntax = subprocess.run(
            ["bash", "-n", str(RELEASE_APP_WIZARD_PATH)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert syntax.returncode == 0, syntax.stderr

    contributing_text = CONTRIBUTING_PATH.read_text(encoding="utf-8")
    assert "RELEASE_PLEASE_CLIENT_ID" in contributing_text
    assert "RELEASE_PLEASE_APP_ID" not in contributing_text
    assert "RELEASE_PLEASE_PRIVATE_KEY" in contributing_text
    assert "release-please" in contributing_text
    assert "gh secret set --env release-please" in contributing_text
    assert "scripts/wizards/setup-release-please-app.sh" in contributing_text
    assert "Automated Release requires a GitHub App" in contributing_text


def test_all_six_workspace_manifests_pin_hatchling_bounds() -> None:
    """Verify root and all five package pyproject.toml files pin hatchling version bounds."""
    manifests = [
        ROOT / "pyproject.toml",
        *sorted((ROOT / "packages").glob("*/pyproject.toml")),
    ]
    assert len(manifests) == 6
    for manifest_path in manifests:
        data = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
        build_system = data.get("build-system", {})
        assert has_pinned_hatchling_bounds(build_system), (
            f"{manifest_path} must pin hatchling version bounds in [build-system], got {build_system!r}"
        )


@pytest.mark.skipif(shutil.which("bash") is None, reason="Bash is required for script execution")
def test_manual_release_please_handoff_keeps_package_scope(
    determine_packages_script: str, tmp_path: Path
) -> None:
    """A reusable workflow call has priority over the caller's manual trigger."""
    assert _run_determine_packages(
        determine_packages_script,
        "refs/heads/main",
        tmp_path,
        cwd=ROOT,
        paths_released='["packages/core"]',
        event_name="workflow_dispatch",
    ) == ["core"]


@pytest.mark.skipif(shutil.which("bash") is None, reason="Bash is required for script execution")
def test_workflow_dispatch_on_main_selects_all_packages_and_reverse_dep_tests(
    determine_packages_script: str, tmp_path: Path
) -> None:
    """Verify workflow_dispatch on main recovers all 5 packages and computes test_packages closure."""
    out_file = tmp_path / "github_output"
    out_file.touch()
    subprocess.run(
        ["bash", "-euo", "pipefail", "-c", determine_packages_script],
        cwd=ROOT,
        env={
            **os.environ,
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_OUTPUT": str(out_file),
        },
        check=True,
        capture_output=True,
        text=True,
    )
    outputs = dict(line.split("=", 1) for line in out_file.read_text(encoding="utf-8").splitlines())
    assert json.loads(outputs["packages"]) == [
        "core",
        "plugins-sinks",
        "plugins-tui",
        "plugins-workflows",
        "providers-airflow",
    ]
    assert json.loads(outputs["test_packages"]) == [
        "core",
        "plugins-sinks",
        "plugins-tui",
        "plugins-workflows",
        "providers-airflow",
    ]
    assert outputs["core_in_test_packages"] == "true"
    assert json.loads(outputs["plugin_test_packages"]) == [
        "plugins-sinks",
        "plugins-tui",
        "plugins-workflows",
        "providers-airflow",
    ]

    # Single-package workflows tag expands test_packages via shared planner
    # (required deps, optional deps, and reverse AST test imports).
    wf_out = tmp_path / "wf_output"
    wf_out.touch()
    subprocess.run(
        ["bash", "-euo", "pipefail", "-c", determine_packages_script],
        cwd=ROOT,
        env={
            **os.environ,
            "GITHUB_REF": "refs/tags/imednet-workflows-v1.2.0",
            "GITHUB_OUTPUT": str(wf_out),
        },
        check=True,
        capture_output=True,
        text=True,
    )
    wf_outputs = dict(
        line.split("=", 1) for line in wf_out.read_text(encoding="utf-8").splitlines()
    )
    assert json.loads(wf_outputs["packages"]) == ["plugins-workflows"]
    assert json.loads(wf_outputs["test_packages"]) == [
        "core",
        "plugins-sinks",
        "plugins-tui",
        "plugins-workflows",
        "providers-airflow",
    ]
    assert wf_outputs["core_in_test_packages"] == "true"
    assert json.loads(wf_outputs["plugin_test_packages"]) == [
        "plugins-sinks",
        "plugins-tui",
        "plugins-workflows",
        "providers-airflow",
    ]


@pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("jq") is None,
    reason="Bash and jq are required for script execution",
)
def test_release_verify_stage_is_cache_free_and_blocks_publish_on_any_failure(
    release_workflow: dict,
) -> None:
    """Verify release.yml omits caches, mirrors main.yml quality/test gates, and fails verify on non-success."""
    action = yaml.load(
        (ROOT / ".github/actions/setup-workspace/action.yml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )
    action_uv_steps = [
        step
        for step in action["runs"]["steps"]
        if str(step.get("uses", "")).startswith("astral-sh/setup-uv@")
    ]
    assert action_uv_steps and action_uv_steps[0]["with"]["enable-cache"] == "false"

    jobs = release_workflow["jobs"]
    for job_id, job in jobs.items():
        for step in job.get("steps", []):
            uses = str(step.get("uses", ""))
            assert not uses.startswith("actions/cache"), (
                f"release.yml:{job_id} must remain cache-free, found {uses}"
            )
            if uses == "./.github/actions/setup-workspace":
                assert step.get("with", {}).get("use-cache") == "false", (
                    f"release.yml:{job_id} setup-workspace must set use-cache: 'false'"
                )
                assert step.get("with", {}).get("save-cache") in (None, "false"), (
                    f"release.yml:{job_id} setup-workspace must not enable save-cache"
                )
            if uses.startswith("astral-sh/setup-uv@"):
                assert step.get("with", {}).get("enable-cache") == "false", (
                    f"release.yml:{job_id} setup-uv must set enable-cache: 'false'"
                )

    quality_runs = "\n".join(
        s.get("run", "") for s in jobs["verify-quality"]["steps"] if "run" in s
    )
    assert "python scripts/run_quality_gates.py --with-pre-commit" in quality_runs
    for forbidden_token in (
        "requirements-txt",
        "--ignore-vuln",
        "UV_NO_CONFIG",
        '"pip-audit==',
        '"semgrep==',
        '"vulture==',
        '"pylint==',
    ):
        assert forbidden_token not in quality_runs, (
            f"Unexpected {forbidden_token!r} in verify-quality"
        )

    assert "verify-test" not in jobs
    plan_outputs = jobs["plan"]["outputs"]
    assert "test_packages" in plan_outputs
    assert "core_in_test_packages" in plan_outputs
    assert "plugin_test_packages" in plan_outputs

    verify_test_core = jobs["verify-test-core"]
    assert verify_test_core["strategy"]["matrix"]["python-version"] == ["3.12", "3.13", "3.14"]
    assert verify_test_core["strategy"]["matrix"]["shard"] == ["1", "2", "3", "4"]
    verify_test_core_setup = next(
        s for s in verify_test_core["steps"] if s.get("uses") == "./.github/actions/setup-workspace"
    )
    assert verify_test_core_setup.get("with", {}).get("extra-groups") == "docs"
    core_stage = next(
        s
        for s in verify_test_core["steps"]
        if s.get("name") == "Verify Artifact Checksums and Stage Wheels"
    )
    assert core_stage.get("env", {}).get("PACKAGES_JSON") == "${{ needs.plan.outputs.packages }}"
    core_install = next(
        s for s in verify_test_core["steps"] if s.get("name") == "Install and Verify Built Wheels"
    )
    assert core_install.get("env", {}).get("PACKAGES_JSON") == "${{ needs.plan.outputs.packages }}"
    assert "python scripts/install_and_verify_wheels.py" in core_install["run"]
    assert "--wheel-dir dist" in core_install["run"]
    assert '--build-matrix "$PACKAGES_JSON"' in core_install["run"]
    assert "--target-package core" in core_install["run"]
    core_runs = "\n".join(s.get("run", "") for s in verify_test_core["steps"] if "run" in s)
    assert "sha256sum --check --strict SHA256SUMS" in core_runs
    assert "uv pip install" not in core_runs
    assert "python scripts/run_package_tests.py --require-wheels core" in core_runs
    assert '--shard-index "$SHARD_INDEX"' in core_runs
    assert "--shard-total 4" in core_runs
    assert "--cov-fail-under 0" in core_runs
    core_cov_upload = next(
        s for s in verify_test_core["steps"] if s.get("name") == "Upload Shard Coverage Data"
    )
    assert core_cov_upload.get("if") == "matrix.python-version == '3.12'"

    verify_core_cov = jobs["verify-core-coverage"]
    assert verify_core_cov["needs"] == ["plan", "verify-test-core"]
    cov_runs = "\n".join(s.get("run", "") for s in verify_core_cov["steps"] if "run" in s)
    assert "coverage combine" in cov_runs
    assert "coverage report --fail-under=90" in cov_runs

    verify_test_plugins = jobs["verify-test-plugins"]
    assert verify_test_plugins["strategy"]["matrix"]["python-version"] == ["3.12", "3.13", "3.14"]
    assert (
        verify_test_plugins["strategy"]["matrix"]["package"]
        == "${{ fromJSON(needs.plan.outputs.plugin_test_packages) }}"
    )
    verify_test_plugins_setup = next(
        s
        for s in verify_test_plugins["steps"]
        if s.get("uses") == "./.github/actions/setup-workspace"
    )
    assert verify_test_plugins_setup.get("with", {}).get("extra-groups") == "docs"
    plugin_stage = next(
        s
        for s in verify_test_plugins["steps"]
        if s.get("name") == "Verify Artifact Checksums and Stage Wheels"
    )
    assert plugin_stage.get("env", {}).get("PACKAGES_JSON") == "${{ needs.plan.outputs.packages }}"
    plugin_install = next(
        s
        for s in verify_test_plugins["steps"]
        if s.get("name") == "Install and Verify Built Wheels"
    )
    assert (
        plugin_install.get("env", {}).get("PACKAGES_JSON") == "${{ needs.plan.outputs.packages }}"
    )
    assert plugin_install.get("env", {}).get("PACKAGE") == "${{ matrix.package }}"
    assert "python scripts/install_and_verify_wheels.py" in plugin_install["run"]
    assert "--wheel-dir dist" in plugin_install["run"]
    assert '--build-matrix "$PACKAGES_JSON"' in plugin_install["run"]
    assert '--target-package "$PACKAGE"' in plugin_install["run"]
    plugin_runs = "\n".join(s.get("run", "") for s in verify_test_plugins["steps"] if "run" in s)
    assert "sha256sum --check --strict SHA256SUMS" in plugin_runs
    assert "uv pip install" not in plugin_runs
    assert 'python scripts/run_package_tests.py --require-wheels "$PACKAGE"' in plugin_runs

    verify_contracts = jobs["verify-contracts"]
    assert verify_contracts["needs"] == ["plan", "build"]
    verify_contracts_setup = next(
        s for s in verify_contracts["steps"] if s.get("uses") == "./.github/actions/setup-workspace"
    )
    assert verify_contracts_setup.get("with", {}).get("use-cache") == "false"
    assert verify_contracts_setup.get("with", {}).get("extra-groups") == "docs"
    contracts_stage = next(
        s
        for s in verify_contracts["steps"]
        if s.get("name") == "Verify Artifact Checksums and Stage Wheels"
    )
    assert (
        contracts_stage.get("env", {}).get("PACKAGES_JSON") == "${{ needs.plan.outputs.packages }}"
    )
    contracts_install = next(
        s for s in verify_contracts["steps"] if s.get("name") == "Install and Verify Built Wheels"
    )
    assert (
        contracts_install.get("env", {}).get("PACKAGES_JSON")
        == "${{ needs.plan.outputs.packages }}"
    )
    assert "python scripts/install_and_verify_wheels.py" in contracts_install["run"]
    assert "--wheel-dir dist" in contracts_install["run"]
    assert '--build-matrix "$PACKAGES_JSON"' in contracts_install["run"]
    assert "--target-package" not in contracts_install["run"]
    contracts_runs = "\n".join(s.get("run", "") for s in verify_contracts["steps"] if "run" in s)
    assert "sha256sum --check --strict SHA256SUMS" in contracts_runs
    assert "uv pip install" not in contracts_runs
    assert "python scripts/run_package_tests.py --require-wheels --contracts" in contracts_runs

    consumption_runs = "\n".join(
        s.get("run", "") for s in jobs["verify-consumption"]["steps"] if "run" in s
    )
    assert "sha256sum --check --strict SHA256SUMS" in consumption_runs
    assert "uv run --locked --inexact --only-group release twine check --strict" in consumption_runs
    assert "scripts/validate_package_consumption.py --wheel-dir dist --require-prebuilt" in (
        consumption_runs
    )

    verify_job = jobs["verify"]
    assert set(verify_job["needs"]) == {
        "plan",
        "build",
        "verify-quality",
        "verify-test-core",
        "verify-core-coverage",
        "verify-test-plugins",
        "verify-contracts",
        "verify-consumption",
    }
    gate_step = verify_job["steps"][0]
    assert (
        gate_step["env"]["CORE_IN_TEST_PACKAGES"]
        == "${{ needs.plan.outputs.core_in_test_packages }}"
    )
    assert (
        gate_step["env"]["PLUGIN_TEST_PACKAGES"] == "${{ needs.plan.outputs.plugin_test_packages }}"
    )
    gate_script = gate_step["run"]
    all_success = {
        "plan": {"result": "success"},
        "build": {"result": "success"},
        "verify-quality": {"result": "success"},
        "verify-test-core": {"result": "success"},
        "verify-core-coverage": {"result": "success"},
        "verify-test-plugins": {"result": "success"},
        "verify-contracts": {"result": "success"},
        "verify-consumption": {"result": "success"},
    }
    for overrides, core_in, plugin_pkgs, expected_rc in (
        ({}, "true", '["plugins-tui"]', 0),
        (
            {
                "verify-test-core": {"result": "skipped"},
                "verify-core-coverage": {"result": "skipped"},
            },
            "false",
            '["plugins-tui"]',
            0,
        ),
        ({"verify-test-plugins": {"result": "skipped"}}, "true", "[]", 0),
        ({"verify-quality": {"result": "failure"}}, "true", '["plugins-tui"]', 1),
        ({"verify-test-core": {"result": "skipped"}}, "true", '["plugins-tui"]', 1),
        ({"verify-core-coverage": {"result": "skipped"}}, "true", '["plugins-tui"]', 1),
        ({"verify-test-plugins": {"result": "skipped"}}, "true", '["plugins-tui"]', 1),
        ({"verify-contracts": {"result": "skipped"}}, "true", '["plugins-tui"]', 1),
        ({"verify-test-core": {"result": "cancelled"}}, "false", '["plugins-tui"]', 1),
        ({"build": {"result": "cancelled"}}, "true", '["plugins-tui"]', 1),
    ):
        payload = {**all_success, **overrides}
        res = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", gate_script],
            env={
                **os.environ,
                "NEEDS_JSON": json.dumps(payload),
                "CORE_IN_TEST_PACKAGES": core_in,
                "PLUGIN_TEST_PACKAGES": plugin_pkgs,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == expected_rc, (
            f"Unexpected rc={res.returncode} for overrides={overrides}, "
            f"core_in={core_in}, plugin_pkgs={plugin_pkgs}: {res.stderr}"
        )


@pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("jq") is None or shutil.which("sha256sum") is None,
    reason="Bash, jq, and sha256sum are required for checksum and release-asset script verification",
)
def test_release_checksum_persistence_retentions_and_github_release_upload(
    release_workflow: dict, tmp_path: Path
) -> None:
    """Verify 30d/90d artifact retentions, downstream SHA-256 checks, and post-publish GitHub Release uploads."""
    jobs = release_workflow["jobs"]
    build_upload = next(
        s
        for s in jobs["build"]["steps"]
        if str(s.get("uses", "")).startswith("actions/upload-artifact@")
    )
    assert build_upload["with"]["name"] == "dist-${{ matrix.package }}"
    assert build_upload["with"]["retention-days"] == "30"

    publish_upload = next(
        s
        for s in jobs["publish-companions"]["steps"]
        if str(s.get("uses", "")).startswith("actions/upload-artifact@")
    )
    assert publish_upload["with"]["name"] == "checksums-${{ matrix.package }}"
    assert publish_upload["with"]["retention-days"] == "90"

    publish_core_upload = next(
        s
        for s in jobs["publish-core"]["steps"]
        if str(s.get("uses", "")).startswith("actions/upload-artifact@")
    )
    assert publish_core_upload["with"]["name"] == "checksums-core"
    assert publish_core_upload["with"]["retention-days"] == "90"

    publish_verify_step = next(
        s for s in jobs["publish-companions"]["steps"] if "sha256sum --check" in s.get("run", "")
    )
    work_dir = tmp_path / "publish_run"
    raw_dist = work_dir / "raw-dist"
    raw_dist.mkdir(parents=True)
    whl = raw_dist / "imednet-1.2.0-py3-none-any.whl"
    sdist = raw_dist / "imednet-1.2.0.tar.gz"
    sbom = raw_dist / "imednet-1.2.0.cdx.json"
    whl.write_bytes(b"wheel-bytes")
    sdist.write_bytes(b"sdist-bytes")
    sbom.write_text('{"bomFormat":"CycloneDX","specVersion":"1.5"}\n', encoding="utf-8")
    subprocess.run(
        [
            "bash",
            "-euo",
            "pipefail",
            "-c",
            "cd raw-dist && sha256sum ./*.whl ./*.tar.gz ./*.cdx.json | sed 's| \\./| |' > SHA256SUMS",
        ],
        cwd=work_dir,
        check=True,
    )

    stage_out = tmp_path / "stage_github_output"
    stage_out.write_text("", encoding="utf-8")
    subprocess.run(
        ["bash", "-euo", "pipefail", "-c", publish_verify_step["run"]],
        cwd=work_dir,
        env={**os.environ, "GITHUB_OUTPUT": str(stage_out)},
        check=True,
    )
    staged_dist_files = {p.name for p in (work_dir / "dist").iterdir()}
    assert staged_dist_files == {"imednet-1.2.0-py3-none-any.whl", "imednet-1.2.0.tar.gz"}
    assert (work_dir / "checksums" / "SHA256SUMS").is_file()
    assert (work_dir / "checksums" / "imednet-1.2.0.cdx.json").is_file()
    assert (
        "sbom_path=checksums/imednet-1.2.0.cdx.json"
        in stage_out.read_text(encoding="utf-8").splitlines()
    )

    # Tampered SBOM fails downstream digest verification before PyPI publish
    sbom.write_text(
        '{"bomFormat":"CycloneDX","specVersion":"1.5","tampered":true}\n', encoding="utf-8"
    )
    tampered_sbom = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", publish_verify_step["run"]],
        cwd=work_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert tampered_sbom.returncode != 0
    sbom.write_text('{"bomFormat":"CycloneDX","specVersion":"1.5"}\n', encoding="utf-8")

    # Tampered wheel fails downstream digest verification before PyPI publish
    whl.write_bytes(b"tampered-wheel-bytes")
    tampered = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", publish_verify_step["run"]],
        cwd=work_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert tampered.returncode != 0

    # Verify post-publish release-assets checks GitHub Releases directly (no polling loop) and uploads SHA256SUMS
    attach_step = next(
        s for s in jobs["release-assets"]["steps"] if "gh release upload" in s.get("run", "")
    )
    assert "RELEASE_WAIT_ATTEMPTS" not in attach_step["run"]
    assert "RELEASE_WAIT_SECONDS" not in attach_step["run"]
    assert "sleep " not in attach_step["run"]
    asset_dir = tmp_path / "assets_run"
    for pkg_dir in ("core", "plugins-tui"):
        target = asset_dir / "packages" / pkg_dir / "pyproject.toml"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / "packages" / pkg_dir / "pyproject.toml", target)
        csum_dir = asset_dir / "checksums" / f"checksums-{pkg_dir}"
        csum_dir.mkdir(parents=True, exist_ok=True)
        (csum_dir / "SHA256SUMS").write_text(f"deadbeef  {pkg_dir}.whl\n", encoding="utf-8")

    bin_dir = tmp_path / "stub_bin"
    bin_dir.mkdir()
    uploads_log = tmp_path / "gh_uploads.jsonl"
    view_counts_file = tmp_path / "gh_view_counts.json"
    stub_gh = bin_dir / "gh"
    core_version = tomllib.loads(
        (ROOT / "packages" / "core" / "pyproject.toml").read_text(encoding="utf-8")
    )["project"]["version"]
    tui_version = tomllib.loads(
        (ROOT / "packages" / "plugins-tui" / "pyproject.toml").read_text(encoding="utf-8")
    )["project"]["version"]
    core_tag = f"imednet-v{core_version}"
    tui_tag = f"imednet-tui-v{tui_version}"
    stub_gh.write_text(
        f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
counts_path = Path({str(view_counts_file)!r})
counts = json.loads(counts_path.read_text(encoding="utf-8")) if counts_path.exists() else {{}}
if args[:2] == ["release", "view"]:
    tag = args[2]
    counts[tag] = counts.get(tag, 0) + 1
    counts_path.write_text(json.dumps(counts), encoding="utf-8")
    if os.environ.get("STUB_FAIL_TUI") == "1" and tag == {tui_tag!r}:
        sys.exit(1)
    if tag in {{{core_tag!r}, {tui_tag!r}, "v9.9.9"}}:
        print(json.dumps({{"assets": []}}))
        sys.exit(0)
    sys.exit(1)
if args[:2] == ["release", "upload"]:
    with open({str(uploads_log)!r}, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(args) + "\\n")
    sys.exit(0)
sys.exit(1)
""",
        encoding="utf-8",
    )
    stub_gh.chmod(0o755)

    runner_temp = tmp_path / "runner_temp"
    runner_temp.mkdir()
    base_asset_env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "GH_TOKEN": "ephemeral-token",
        "GITHUB_REPOSITORY": "fderuiter/imednet-toolkit",
        "GITHUB_REF": "refs/tags/v9.9.9",
        "RUNNER_TEMP": str(runner_temp),
        "PACKAGES_JSON": '["core", "plugins-tui"]',
    }
    subprocess.run(
        ["bash", "-euo", "pipefail", "-c", attach_step["run"]],
        cwd=asset_dir,
        env=base_asset_env,
        check=True,
        capture_output=True,
        text=True,
    )
    logged_calls = [
        json.loads(line) for line in uploads_log.read_text(encoding="utf-8").splitlines()
    ]
    uploaded_tags = [call[2] for call in logged_calls]
    assert uploaded_tags == [core_tag, tui_tag, "v9.9.9"]
    assert all("--clobber" not in call for call in logged_calls)
    view_counts = json.loads(view_counts_file.read_text(encoding="utf-8"))
    assert view_counts[core_tag] == 1
    assert view_counts[tui_tag] == 1

    # Missing GitHub Release must fail immediately on first check without polling
    view_counts_file.unlink()
    missing_res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", attach_step["run"]],
        cwd=asset_dir,
        env={
            **base_asset_env,
            "STUB_FAIL_TUI": "1",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing_res.returncode != 0
    assert tui_tag in missing_res.stderr
    failed_view_counts = json.loads(view_counts_file.read_text(encoding="utf-8"))
    assert failed_view_counts[tui_tag] == 1


def test_release_workflow_fetches_tags_and_verifies_wheel_bounds_and_spi_before_upload(
    release_workflow: dict,
) -> None:
    """Verify build and verify-consumption fetch tags with persist-credentials: false and validate bounds/SPI."""
    steps = release_workflow["jobs"]["build"]["steps"]
    step_names = [s.get("name") for s in steps]

    checkout_step = next(s for s in steps if s.get("name") == "Checkout repository")
    assert checkout_step["with"]["fetch-depth"] == "0"
    assert checkout_step["with"]["fetch-tags"] == "true"
    assert checkout_step["with"]["persist-credentials"] == "false"

    consumption_checkout = next(
        s
        for s in release_workflow["jobs"]["verify-consumption"]["steps"]
        if s.get("name") == "Checkout repository"
    )
    assert consumption_checkout["with"]["fetch-depth"] == "0"
    assert consumption_checkout["with"]["fetch-tags"] == "true"
    assert consumption_checkout["with"]["persist-credentials"] == "false"

    restore_idx = step_names.index("Restore Internal Dependencies")
    verify_idx = step_names.index("Verify Wheel Bounds and SPI Compatibility")
    upload_idx = step_names.index("Upload Package Artifact")
    assert restore_idx < upload_idx
    assert verify_idx < upload_idx

    restore_step = steps[restore_idx]
    assert restore_step.get("if") == "always()"
    assert "tighten_dependencies.py --restore" in restore_step["run"]

    verify_step = steps[verify_idx]
    assert verify_step["env"] == {
        "PACKAGE": "${{ matrix.package }}",
        "RELEASING_PACKAGES": "${{ needs.plan.outputs.packages }}",
    }
    assert "${{" not in verify_step["run"]
    assert 'tighten_dependencies.py --verify-wheels "packages/$PACKAGE/dist"' in verify_step["run"]
    assert "validate_package_consumption.py" in verify_step["run"]
    assert "--verify-release" in verify_step["run"]
    assert '--package "$PACKAGE"' in verify_step["run"]
    assert '--releasing-packages "$RELEASING_PACKAGES"' in verify_step["run"]


def test_shared_build_constraints_pin_hatchling_across_main_and_release_workflows(
    release_workflow: dict,
) -> None:
    """Verify build-constraints.txt hash-pins hatchling closure and is enforced across workflows."""
    from scripts import audit_dependencies

    constraints_path = ROOT / "build-constraints.txt"
    assert constraints_path.is_file()
    pinned_packages = audit_dependencies.collect_build_constraint_packages(constraints_path)
    assert ("hatchling", "1.33.0") in pinned_packages
    pinned_names = {name for name, _ in pinned_packages}
    assert {
        "editables",
        "hatchling",
        "packaging",
        "pathspec",
        "pluggy",
        "tomlkit",
        "trove-classifiers",
    }.issubset(pinned_names)

    release_build_step = next(
        s
        for s in release_workflow["jobs"]["build"]["steps"]
        if s.get("name") == "Build Package Distribution and Checksums"
    )
    release_run = release_build_step["run"]
    assert "--build-constraints ../../build-constraints.txt" in release_run
    assert "--require-build-hashes" in release_run
    assert "--preview-features build-dependency-hashes" in release_run
    assert "printf 'hatchling==" not in release_run
    assert "$RUNNER_TEMP/build-constraints.txt" not in release_run

    for wf_path in (CI_WORKFLOW_PATH, MAIN_ASSURANCE_WORKFLOW_PATH):
        wf = yaml.load(
            wf_path.read_text(encoding="utf-8"),
            Loader=yaml.BaseLoader,
        )
        build_step = next(
            s for s in wf["jobs"]["build"]["steps"] if s.get("name") == "Build Workspace Packages"
        )
        assert "--build-constraints ../../build-constraints.txt" in build_step["run"]
        assert "--require-build-hashes" in build_step["run"]
        assert "--preview-features build-dependency-hashes" in build_step["run"]


@pytest.mark.skipif(shutil.which("bash") is None, reason="Bash is required for script execution")
def test_workflow_dispatch_scoped_packages_input_and_validation(
    release_workflow: dict,
    determine_packages_script: str,
    tmp_path: Path,
) -> None:
    """Verify workflow_dispatch packages input scopes main recovery and fails fast on invalid names."""
    dispatch_cfg = release_workflow["on"]["workflow_dispatch"]
    packages_input = dispatch_cfg["inputs"]["packages"]
    assert packages_input["required"] == "false"
    assert packages_input["type"] == "string"

    plan_steps = release_workflow["jobs"]["plan"]["steps"]
    determine_step = next(s for s in plan_steps if s.get("id") == "determine-packages")
    assert determine_step["env"] == {
        "DISPATCH_PACKAGES": "${{ inputs.packages }}",
        "PATHS_RELEASED": "${{ inputs.paths_released }}",
    }

    def run_dispatch(dispatch_packages: str) -> subprocess.CompletedProcess[str]:
        out_file = tmp_path / "dispatch_output"
        out_file.write_text("", encoding="utf-8")
        return subprocess.run(
            ["bash", "-euo", "pipefail", "-c", determine_packages_script],
            cwd=ROOT,
            env={
                **os.environ,
                "GITHUB_REF": "refs/heads/main",
                "GITHUB_EVENT_NAME": "workflow_dispatch",
                "DISPATCH_PACKAGES": dispatch_packages,
                "GITHUB_OUTPUT": str(out_file),
            },
            capture_output=True,
            text=True,
            check=False,
        )

    # Single package scoped dispatch
    res = run_dispatch("plugins-tui")
    assert res.returncode == 0, res.stderr
    outputs = dict(
        line.split("=", 1)
        for line in (tmp_path / "dispatch_output").read_text(encoding="utf-8").splitlines()
    )
    assert json.loads(outputs["packages"]) == ["plugins-tui"]
    assert json.loads(outputs["test_packages"]) == ["core", "plugins-tui"]

    # Comma-separated packages with whitespace, deduplication, and reverse-dep test expansion
    res = run_dispatch(" plugins-workflows , plugins-sinks , plugins-workflows ")
    assert res.returncode == 0, res.stderr
    outputs = dict(
        line.split("=", 1)
        for line in (tmp_path / "dispatch_output").read_text(encoding="utf-8").splitlines()
    )
    assert json.loads(outputs["packages"]) == ["plugins-workflows", "plugins-sinks"]
    assert json.loads(outputs["test_packages"]) == [
        "core",
        "plugins-sinks",
        "plugins-tui",
        "plugins-workflows",
        "providers-airflow",
    ]

    # Blank / whitespace input falls back to all five active packages
    res = run_dispatch("   ")
    assert res.returncode == 0, res.stderr
    outputs = dict(
        line.split("=", 1)
        for line in (tmp_path / "dispatch_output").read_text(encoding="utf-8").splitlines()
    )
    assert json.loads(outputs["packages"]) == [
        "core",
        "plugins-sinks",
        "plugins-tui",
        "plugins-workflows",
        "providers-airflow",
    ]

    # Invalid or empty segments fail fast in plan
    for invalid_input in ("unknown-package", "core,not-a-package", ",", "core,"):
        bad = run_dispatch(invalid_input)
        assert bad.returncode != 0, f"Expected failure for invalid packages input {invalid_input!r}"
        assert "Invalid package" in bad.stderr


@pytest.mark.skipif(shutil.which("bash") is None, reason="Bash is required for script execution")
def test_publish_pypi_existence_check_gates_attestation_publish_and_checksum_upload(
    release_workflow: dict,
    tmp_path: Path,
) -> None:
    """Verify publish jobs check PyPI release/project state, gate upload, and diagnose first-time OIDC errors."""
    for job_id, expected_pkg_env in (
        ("publish-companions", "${{ matrix.package }}"),
        ("publish-core", "core"),
    ):
        publish_job = release_workflow["jobs"][job_id]
        steps = publish_job["steps"]
        step_names = [s.get("name") for s in steps]

        checkout_step = next(s for s in steps if s.get("name") == "Checkout repository")
        assert SHA_PINNED_ACTION_RE.match(checkout_step["uses"])
        assert checkout_step["with"]["persist-credentials"] == "false"

        check_idx = step_names.index("Check PyPI Publication State")
        attest_idx = step_names.index("Attest Build Provenance")
        publish_idx = step_names.index("Publish to PyPI")
        diag_idx = step_names.index("Diagnose First-Time OIDC Publish Failure")
        upload_idx = step_names.index("Upload Checksum Artifact")
        assert check_idx < attest_idx < publish_idx < diag_idx < upload_idx

        expected_gate = "steps.pypi-check.outputs.already_published != 'true'"
        assert steps[check_idx]["id"] == "pypi-check"
        assert steps[check_idx]["env"] == {"PACKAGE": expected_pkg_env}
        assert steps[attest_idx].get("if") == expected_gate
        assert steps[publish_idx].get("id") == "pypi-publish"
        assert steps[publish_idx].get("if") == expected_gate
        assert steps[upload_idx].get("if") == expected_gate

        diag_if = " ".join(str(steps[diag_idx].get("if", "")).split())
        assert diag_if == (
            "failure() && steps.pypi-publish.outcome == 'failure' && "
            "steps.pypi-check.outputs.project_exists == 'false'"
        )
        assert steps[diag_idx].get("env") == {
            "PYPI_PROJECT_NAME": "${{ steps.pypi-check.outputs.package_name }}"
        }

        if job_id == "publish-core":
            companion_idx = step_names.index("Verify Core Companion Dependencies on PyPI")
            assert check_idx < companion_idx < attest_idx
            assert steps[companion_idx].get("if") == expected_gate
            assert "--allow-unregistered-companions" in steps[companion_idx].get("run", "")

    steps = release_workflow["jobs"]["publish-companions"]["steps"]
    check_step = next(s for s in steps if s.get("name") == "Check PyPI Publication State")
    diag_step = next(
        s for s in steps if s.get("name") == "Diagnose First-Time OIDC Publish Failure"
    )

    tui_data = tomllib.loads(
        (ROOT / "packages" / "plugins-tui" / "pyproject.toml").read_text(encoding="utf-8")
    )
    release_path = f"/pypi/{tui_data['project']['name']}/{tui_data['project']['version']}/json"
    project_path = f"/pypi/{tui_data['project']['name']}/json"

    status_map = {"release": 200, "project": 200}
    seen_paths: list[str] = []

    class _PyPIHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen_paths.append(self.path)
            code = status_map["release"] if self.path == release_path else status_map["project"]
            self.send_response(code)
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
        pypi_script = check_step["run"]
        base_env = {
            **os.environ,
            "PACKAGE": "plugins-tui",
            "PYPI_BASE_URL": f"http://127.0.0.1:{port}",
        }

        # Release HTTP 200 -> already_published=true, project_exists=true
        out_200 = tmp_path / "out_200"
        out_200.write_text("", encoding="utf-8")
        status_map["release"] = 200
        status_map["project"] = 200
        res_200 = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", pypi_script],
            cwd=ROOT,
            env={**base_env, "GITHUB_OUTPUT": str(out_200)},
            capture_output=True,
            text=True,
            check=True,
        )
        assert res_200.returncode == 0
        lines_200 = out_200.read_text(encoding="utf-8").splitlines()
        assert "already_published=true" in lines_200
        assert "project_exists=true" in lines_200
        assert f"package_name={tui_data['project']['name']}" in lines_200

        # Release HTTP 404 + project HTTP 200 -> already_published=false, project_exists=true
        out_existing = tmp_path / "out_existing"
        out_existing.write_text("", encoding="utf-8")
        status_map["release"] = 404
        status_map["project"] = 200
        res_existing = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", pypi_script],
            cwd=ROOT,
            env={**base_env, "GITHUB_OUTPUT": str(out_existing)},
            capture_output=True,
            text=True,
            check=True,
        )
        assert res_existing.returncode == 0
        lines_existing = out_existing.read_text(encoding="utf-8").splitlines()
        assert "already_published=false" in lines_existing
        assert "project_exists=true" in lines_existing

        # Release HTTP 404 + project HTTP 404 -> already_published=false, project_exists=false
        out_new = tmp_path / "out_new"
        out_new.write_text("", encoding="utf-8")
        status_map["release"] = 404
        status_map["project"] = 404
        res_new = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", pypi_script],
            cwd=ROOT,
            env={**base_env, "GITHUB_OUTPUT": str(out_new)},
            capture_output=True,
            text=True,
            check=True,
        )
        assert res_new.returncode == 0
        lines_new = out_new.read_text(encoding="utf-8").splitlines()
        assert "already_published=false" in lines_new
        assert "project_exists=false" in lines_new

        # Release HTTP 500 -> fails non-zero
        out_500 = tmp_path / "out_500"
        out_500.write_text("", encoding="utf-8")
        status_map["release"] = 500
        res_500 = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", pypi_script],
            cwd=ROOT,
            env={**base_env, "GITHUB_OUTPUT": str(out_500)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_500.returncode != 0
        assert "500" in res_500.stderr
        assert out_500.read_text(encoding="utf-8") == ""

        assert seen_paths == [
            release_path,
            release_path,
            project_path,
            release_path,
            project_path,
            release_path,
        ]
    finally:
        server.shutdown()
        server.server_close()

    # Diagnostic step emits exact PyPI Pending Trusted Publisher guidance
    diag_res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", diag_step["run"]],
        cwd=ROOT,
        env={**os.environ, "PYPI_PROJECT_NAME": "imednet-workflows"},
        capture_output=True,
        text=True,
        check=True,
    )
    for expected_text in (
        "https://pypi.org/manage/account/publishing/",
        "PyPI Project Name: imednet-workflows",
        "Owner: fderuiter",
        "Repository name: imednet-toolkit",
        "Workflow name: release.yml",
        "Environment name: pypi",
        "scripts/wizards/setup-pypi-oidc.sh",
    ):
        assert expected_text in diag_res.stderr


def test_core_companion_preflight_blocks_when_companion_missing(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify core companion preflight handles strict 404 blocking, 404 warnings, and 500/network fail-closed."""
    import urllib.error

    import pypi_release_preflight as preflight

    companions = preflight.discover_core_companion_distributions(ROOT)
    assert companions == ["imednet-plugins-sinks", "imednet-tui", "imednet-workflows"]

    status_overrides: dict[str, int] = {}

    class _CompanionHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parts = [p for p in self.path.split("/") if p]
            pkg_name = parts[1] if len(parts) >= 3 else ""
            code = status_overrides.get(pkg_name, 200)
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _CompanionHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        assert (
            preflight.verify_core_companions_on_pypi(
                repo_root=ROOT, pypi_base_url=base_url, retries=1, retry_delay=0
            )
            == []
        )

        # Default strict mode blocks HTTP 404 companions
        status_overrides.clear()
        status_overrides.update({"imednet-workflows": 404, "imednet-plugins-sinks": 404})
        failures = preflight.verify_core_companions_on_pypi(
            repo_root=ROOT, pypi_base_url=base_url, retries=1, retry_delay=0
        )
        assert len(failures) == 2
        assert any("imednet-workflows" in f and "404" in f for f in failures)
        assert any("imednet-plugins-sinks" in f and "404" in f for f in failures)

        # --allow-unregistered-companions treats HTTP 404 as non-blocking warning annotation
        capsys.readouterr()
        rc = preflight.main(
            [
                "--verify-core-companions",
                "--allow-unregistered-companions",
                "--repo-root",
                str(ROOT),
                "--pypi-base-url",
                base_url,
                "--retries",
                "1",
                "--retry-delay",
                "0",
            ]
        )
        assert rc == 0
        captured = capsys.readouterr()
        assert "::warning" in captured.out
        assert "imednet-plugins-sinks" in captured.out
        assert "imednet-workflows" in captured.out
        assert "scripts/wizards/setup-pypi-oidc.sh" in captured.out

        # --allow-unregistered-companions still fails closed on HTTP 500
        status_overrides.clear()
        status_overrides.update({"imednet-workflows": 404, "imednet-plugins-sinks": 500})
        capsys.readouterr()
        rc_500 = preflight.main(
            [
                "--verify-core-companions",
                "--allow-unregistered-companions",
                "--repo-root",
                str(ROOT),
                "--pypi-base-url",
                base_url,
                "--retries",
                "1",
                "--retry-delay",
                "0",
            ]
        )
        assert rc_500 == 1
        captured_500 = capsys.readouterr()
        assert "imednet-plugins-sinks" in captured_500.err
        assert "500" in captured_500.err
        assert "::warning" in captured_500.out
        assert "imednet-workflows" in captured_500.out
    finally:
        server.shutdown()
        server.server_close()

    # --allow-unregistered-companions still fails closed on network errors
    def _raise_url_error(url: str, *, timeout: float = 30.0) -> int:
        raise urllib.error.URLError("connection timed out")

    monkeypatch.setattr(preflight, "_query_http_status", _raise_url_error)
    capsys.readouterr()
    rc_net = preflight.main(
        [
            "--verify-core-companions",
            "--allow-unregistered-companions",
            "--repo-root",
            str(ROOT),
            "--retries",
            "1",
            "--retry-delay",
            "0",
        ]
    )
    assert rc_net == 1
    captured_net = capsys.readouterr()
    assert "connection timed out" in captured_net.err


@pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("jq") is None,
    reason="Bash and jq are required for release-assets script verification",
)
def test_release_assets_skips_existing_checksums_and_recovers_partial_publish_failures(
    release_workflow: dict,
    tmp_path: Path,
) -> None:
    """Verify release-assets never clobbers SHA256SUMS, attaches available assets on partial failure, and fails afterward."""
    raw_workflow = RELEASE_WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "--clobber" not in raw_workflow

    release_assets_job = release_workflow["jobs"]["release-assets"]
    assert " ".join(str(release_assets_job["if"]).split()) == (
        "always() && !cancelled() && needs.plan.result == 'success' && "
        "needs.plan.outputs.packages != '[]' && "
        "( needs.publish-companions.result == 'success' || "
        "needs.publish-companions.result == 'failure' || "
        "needs.publish-core.result == 'success' || "
        "needs.publish-core.result == 'failure' )"
    )

    steps = release_assets_job["steps"]
    attach_step = next(s for s in steps if "gh release upload" in s.get("run", ""))
    fail_step = next(s for s in steps if s.get("name") == "Report Partial Publish Failure")
    assert (
        fail_step.get("if")
        == "needs.publish-companions.result == 'failure' || needs.publish-core.result == 'failure'"
    )
    fail_res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", fail_step["run"]],
        capture_output=True,
        text=True,
        check=False,
    )
    assert fail_res.returncode != 0

    # Set up workspace with checksums for core and plugins-sinks, but NOT plugins-tui
    # (simulating plugins-tui failed in publish or was already_published on PyPI).
    # core already has SHA256SUMS on GitHub Releases (must be skipped without clobbering);
    # plugins-sinks does NOT have SHA256SUMS yet (must be uploaded).
    asset_dir = tmp_path / "partial_assets_run"
    for pkg_dir in ("core", "plugins-sinks", "plugins-tui"):
        target = asset_dir / "packages" / pkg_dir / "pyproject.toml"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / "packages" / pkg_dir / "pyproject.toml", target)
    for pkg_dir in ("core", "plugins-sinks"):
        csum_dir = asset_dir / "checksums" / f"checksums-{pkg_dir}"
        csum_dir.mkdir(parents=True, exist_ok=True)
        (csum_dir / "SHA256SUMS").write_text(f"deadbeef  {pkg_dir}.whl\n", encoding="utf-8")

    core_ver = tomllib.loads(
        (ROOT / "packages" / "core" / "pyproject.toml").read_text(encoding="utf-8")
    )["project"]["version"]
    sinks_ver = tomllib.loads(
        (ROOT / "packages" / "plugins-sinks" / "pyproject.toml").read_text(encoding="utf-8")
    )["project"]["version"]
    core_tag = f"imednet-v{core_ver}"
    sinks_tag = f"imednet-plugins-sinks-v{sinks_ver}"

    bin_dir = tmp_path / "stub_bin_partial"
    bin_dir.mkdir()
    uploads_log = tmp_path / "partial_uploads.jsonl"
    stub_gh = bin_dir / "gh"
    stub_gh.write_text(
        f"""#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
if args[:2] == ["release", "view"]:
    tag = args[2]
    if tag == {core_tag!r}:
        print(json.dumps({{"assets": [{{"name": "SHA256SUMS"}}]}}))
        sys.exit(0)
    if tag == {sinks_tag!r}:
        print(json.dumps({{"assets": []}}))
        sys.exit(0)
    if tag == "v9.9.9":
        print(json.dumps({{"assets": [{{"name": "SHA256SUMS"}}]}}))
        sys.exit(0)
    sys.exit(1)
if args[:2] == ["release", "upload"]:
    with open({str(uploads_log)!r}, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(args) + "\\n")
    sys.exit(0)
sys.exit(1)
""",
        encoding="utf-8",
    )
    stub_gh.chmod(0o755)

    runner_temp = tmp_path / "runner_temp_partial"
    runner_temp.mkdir()
    res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", attach_step["run"]],
        cwd=asset_dir,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "GH_TOKEN": "ephemeral-token",
            "GITHUB_REPOSITORY": "fderuiter/imednet-toolkit",
            "GITHUB_REF": "refs/tags/v9.9.9",
            "RUNNER_TEMP": str(runner_temp),
            "PACKAGES_JSON": '["core", "plugins-sinks", "plugins-tui"]',
            "RELEASE_WAIT_ATTEMPTS": "2",
            "RELEASE_WAIT_SECONDS": "0",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Skipping plugins-tui" in res.stdout
    assert f"GitHub Release {core_tag} already has SHA256SUMS; skipping upload." in res.stdout
    assert "GitHub Release v9.9.9 already has SHA256SUMS; skipping combined upload." in res.stdout

    logged_calls = [
        json.loads(line) for line in uploads_log.read_text(encoding="utf-8").splitlines()
    ]
    assert [call[2] for call in logged_calls] == [sinks_tag]
    assert all("--clobber" not in call for call in logged_calls)


@pytest.mark.skipif(shutil.which("bash") is None, reason="Bash is required for script execution")
@pytest.mark.skipif(shutil.which("jq") is None, reason="jq is required for release recovery")
@pytest.mark.parametrize("version_bumped", [False, True])
def test_release_please_recovers_pypi_handoff_from_push(
    release_please_workflow: dict,
    tmp_path: Path,
    version_bumped: bool,
) -> None:
    """An already-created GitHub release must still be sent to the publisher."""
    steps = release_please_workflow["jobs"]["release-please"]["steps"]
    step = next(s for s in steps if s.get("id") == "recover-release")
    assert step["if"] == (
        "${{ github.event_name == 'push' && steps.release.outputs.releases_created != 'true' }}"
    )
    checkout = next(s for s in steps if s.get("name") == "Checkout Push for Release Recovery")
    assert checkout["if"] == step["if"]
    assert checkout["with"] == {
        "ref": "${{ github.sha }}",
        "fetch-depth": "0",
        "persist-credentials": "false",
    }

    def git(*args: str) -> str:
        result = subprocess.run(
            ["git", *args], cwd=tmp_path, capture_output=True, text=True, check=True
        )
        return result.stdout.strip()

    git("init", "-q")
    git("config", "user.name", "Release Test")
    git("config", "user.email", "release-test@example.com")
    (tmp_path / "packages" / "core").mkdir(parents=True)
    (tmp_path / "packages" / "core" / "pyproject.toml").touch()
    (tmp_path / "scripts").mkdir()
    shutil.copyfile(ROOT / "scripts" / "release_plan.py", tmp_path / "scripts" / "release_plan.py")
    manifest = tmp_path / ".release-please-manifest.json"
    manifest.write_text('{"packages/core": "1.1.0"}', encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "before release")
    before = git("rev-parse", "HEAD")

    if version_bumped:
        manifest.write_text('{"packages/core": "2.0.0"}', encoding="utf-8")
        git("add", manifest.name)
    git("commit", "--allow-empty", "-qm", "pushed change")
    head = git("rev-parse", "HEAD")

    output = tmp_path / "output"
    subprocess.run(
        ["bash", "-euo", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        env={**os.environ, "BEFORE_SHA": before, "GITHUB_SHA": head, "GITHUB_OUTPUT": str(output)},
        capture_output=True,
        text=True,
        check=True,
    )

    if version_bumped:
        assert output.read_text(encoding="utf-8").splitlines() == [
            'paths_released=["packages/core"]',
            f"release_ref={head}",
        ]
    else:
        assert not output.exists()


def test_release_please_resolves_released_commit_sha_and_passes_release_ref(
    release_please_workflow: dict,
    tmp_path: Path,
) -> None:
    """Verify release-please.yml resolves exact release commit SHA from outputs or tag fallback and fails closed."""
    steps = release_please_workflow["jobs"]["release-please"]["steps"]
    step_ids = [s.get("id") for s in steps]
    assert step_ids.index("release") < step_ids.index("resolve-release-ref")

    resolve_step = next(s for s in steps if s.get("id") == "resolve-release-ref")
    assert resolve_step["if"] == "${{ steps.release.outputs.releases_created == 'true' }}"
    assert resolve_step["env"] == {
        "GH_TOKEN": "${{ steps.app-token.outputs.token }}",
        "PATHS_RELEASED": "${{ steps.release.outputs.paths_released }}",
        "RELEASE_OUTPUTS": "${{ toJSON(steps.release.outputs) }}",
    }
    assert "${{" not in resolve_step["run"]

    sha_a = "a" * 40
    sha_b = "b" * 40
    bin_dir = tmp_path / "stub_gh_bin"
    bin_dir.mkdir()
    stub_gh = bin_dir / "gh"
    stub_gh.write_text(
        f"""#!/usr/bin/env python3
import sys
args = sys.argv[1:]
if len(args) >= 2 and args[0] == "api" and args[1].endswith("/commits/imednet-v2.0.0"):
    print({sha_a!r})
    sys.exit(0)
if len(args) >= 2 and args[0] == "api" and args[1].endswith("/commits/imednet-tui-v1.1.0"):
    print({sha_a!r})
    sys.exit(0)
sys.exit(1)
""",
        encoding="utf-8",
    )
    stub_gh.chmod(0o755)

    def _run_resolve(paths_released: str, release_outputs: dict[str, str]) -> tuple[int, str, str]:
        out_file = tmp_path / "resolve_out"
        out_file.write_text("", encoding="utf-8")
        proc = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", resolve_step["run"]],
            env={
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "GH_TOKEN": "ephemeral-token",
                "GITHUB_REPOSITORY": "fderuiter/imednet-toolkit",
                "PATHS_RELEASED": paths_released,
                "RELEASE_OUTPUTS": json.dumps(release_outputs),
                "GITHUB_OUTPUT": str(out_file),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode, out_file.read_text(encoding="utf-8"), proc.stderr

    # Direct --sha outputs agreeing across multiple released packages
    rc, out, stderr = _run_resolve(
        '["packages/core", "packages/plugins-tui"]',
        {
            "packages/core--sha": sha_a,
            "packages/plugins-tui--sha": sha_a,
        },
    )
    assert rc == 0, stderr
    assert out.splitlines() == [f"release_ref={sha_a}"]

    # Fallback to gh api commits/<tag> when --sha is absent
    rc, out, stderr = _run_resolve(
        '["packages/core", "packages/plugins-tui"]',
        {
            "packages/core--tag_name": "imednet-v2.0.0",
            "packages/plugins-tui--tag_name": "imednet-tui-v1.1.0",
        },
    )
    assert rc == 0, stderr
    assert out.splitlines() == [f"release_ref={sha_a}"]

    # Conflicting SHAs across released paths must fail closed
    rc, out, stderr = _run_resolve(
        '["packages/core", "packages/plugins-tui"]',
        {
            "packages/core--sha": sha_a,
            "packages/plugins-tui--sha": sha_b,
        },
    )
    assert rc != 0
    assert "Conflicting release commit SHAs" in stderr
    assert out == ""

    # Missing both --sha and --tag_name must fail closed
    rc, out, stderr = _run_resolve('["packages/core"]', {})
    assert rc != 0
    assert "Missing both" in stderr
    assert out == ""


def test_release_workflow_pins_every_checkout_to_release_ref(release_workflow: dict) -> None:
    """Verify every actions/checkout step in release.yml pins inputs.release_ref || github.sha."""
    expected_ref = "${{ inputs.release_ref || github.sha }}"
    checkout_jobs: list[str] = []

    for job_id, job in release_workflow["jobs"].items():
        for step in job.get("steps", []):
            uses = str(step.get("uses", ""))
            if uses.startswith("actions/checkout@"):
                checkout_jobs.append(job_id)
                step_with = step.get("with", {})
                assert step_with.get("ref") == expected_ref, (
                    f"release.yml:{job_id} actions/checkout must pin ref: {expected_ref!r}, "
                    f"got {step_with.get('ref')!r}"
                )
                assert step_with.get("persist-credentials") == "false"

    assert set(checkout_jobs) == {
        "plan",
        "build",
        "verify-quality",
        "verify-test-core",
        "verify-core-coverage",
        "verify-test-plugins",
        "verify-contracts",
        "verify-consumption",
        "publish-companions",
        "publish-core",
        "release-assets",
        "verify-pypi-parity",
    }


@pytest.mark.skipif(shutil.which("bash") is None, reason="Bash is required for script execution")
def test_plan_verify_release_versions_matches_checked_out_pyproject_and_tags(
    release_workflow: dict,
    tmp_path: Path,
) -> None:
    """Verify plan validates checked-out pyproject.toml versions against manifest and released tag SHA."""
    plan_steps = release_workflow["jobs"]["plan"]["steps"]
    step_ids = [s.get("id") for s in plan_steps]
    assert (
        step_ids.index("determine-packages")
        < step_ids.index("verify-release-versions")
        < step_ids.index("verify-releases")
    )

    verify_versions_step = next(s for s in plan_steps if s.get("id") == "verify-release-versions")
    assert verify_versions_step["if"] == "steps.determine-packages.outputs.packages != '[]'"
    assert verify_versions_step["env"] == {
        "GH_TOKEN": "${{ github.token }}",
        "PACKAGES_JSON": "${{ steps.determine-packages.outputs.packages }}",
        "RELEASE_REF": "${{ inputs.release_ref }}",
    }
    assert "${{" not in verify_versions_step["run"]

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    shutil.copy2(MANIFEST_PATH, repo_dir / ".release-please-manifest.json")
    shutil.copy2(RELEASE_PLEASE_CONFIG_PATH, repo_dir / "release-please-config.json")
    for pkg_dir in ("core", "plugins-tui"):
        target = repo_dir / "packages" / pkg_dir / "pyproject.toml"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / "packages" / pkg_dir / "pyproject.toml", target)

    git_bin = shutil.which("git") or "/usr/bin/git"
    subprocess.run([git_bin, "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        [git_bin, "config", "user.email", "ci@example.com"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [git_bin, "config", "user.name", "ci"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run([git_bin, "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        [git_bin, "commit", "-m", "release"], cwd=repo_dir, check=True, capture_output=True
    )
    head_sha = subprocess.run(
        [git_bin, "rev-parse", "HEAD"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    core_ver = tomllib.loads(
        (repo_dir / "packages" / "core" / "pyproject.toml").read_text(encoding="utf-8")
    )["project"]["version"]
    tui_ver = tomllib.loads(
        (repo_dir / "packages" / "plugins-tui" / "pyproject.toml").read_text(encoding="utf-8")
    )["project"]["version"]
    core_tag = f"imednet-v{core_ver}"
    tui_tag = f"imednet-tui-v{tui_ver}"

    bin_dir = tmp_path / "gh_bin"
    bin_dir.mkdir()
    stub_gh = bin_dir / "gh"
    stub_gh.write_text(
        f"""#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
if len(args) >= 2 and args[0] == "api":
    path = args[1]
    if path.endswith("/commits/{core_tag}"):
        print(os.environ.get("CORE_TAG_SHA", {head_sha!r}))
        sys.exit(0)
    if path.endswith("/commits/{tui_tag}"):
        print(os.environ.get("TUI_TAG_SHA", {head_sha!r}))
        sys.exit(0)
sys.exit(1)
""",
        encoding="utf-8",
    )
    stub_gh.chmod(0o755)

    base_env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "GH_TOKEN": "ephemeral-token",
        "GITHUB_REPOSITORY": "fderuiter/imednet-toolkit",
        "GITHUB_REF": "refs/heads/main",
        "PACKAGES_JSON": '["core", "plugins-tui"]',
        "RELEASE_REF": head_sha,
    }

    # Matching checkout, manifest, pyproject.toml, and tag SHAs succeed
    ok = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", verify_versions_step["run"]],
        cwd=repo_dir,
        env=base_env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert f"matches release tag {core_tag}" in ok.stdout
    assert f"matches release tag {tui_tag}" in ok.stdout

    # Stale checkout (HEAD != RELEASE_REF) fails immediately
    stale = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", verify_versions_step["run"]],
        cwd=repo_dir,
        env={**base_env, "RELEASE_REF": "0" * 40},
        capture_output=True,
        text=True,
        check=False,
    )
    assert stale.returncode != 0
    assert "does not match release_ref" in stale.stderr

    # Tag pointing to a different commit SHA than RELEASE_REF fails immediately
    wrong_tag_sha = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", verify_versions_step["run"]],
        cwd=repo_dir,
        env={**base_env, "TUI_TAG_SHA": "f" * 40},
        capture_output=True,
        text=True,
        check=False,
    )
    assert wrong_tag_sha.returncode != 0
    assert f"Tag {tui_tag} points to" in wrong_tag_sha.stderr

    # workflow_dispatch (empty RELEASE_REF) succeeds on main, fails on mismatched tag ref
    dispatch_ok = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", verify_versions_step["run"]],
        cwd=repo_dir,
        env={**base_env, "RELEASE_REF": ""},
        capture_output=True,
        text=True,
        check=True,
    )
    assert f"matches release tag {core_tag}" in dispatch_ok.stdout

    dispatch_bad_tag = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", verify_versions_step["run"]],
        cwd=repo_dir,
        env={**base_env, "RELEASE_REF": "", "GITHUB_REF": "refs/tags/imednet-v0.0.1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert dispatch_bad_tag.returncode != 0
    assert "does not match GITHUB_REF" in dispatch_bad_tag.stderr

    # pyproject.toml version disagreeing with .release-please-manifest.json fails
    core_toml = repo_dir / "packages" / "core" / "pyproject.toml"
    original_toml = core_toml.read_text(encoding="utf-8")
    core_toml.write_text(
        original_toml.replace(f'version = "{core_ver}"', 'version = "9.9.9"', 1),
        encoding="utf-8",
    )
    mismatch = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", verify_versions_step["run"]],
        cwd=repo_dir,
        env={**base_env, "RELEASE_REF": ""},
        capture_output=True,
        text=True,
        check=False,
    )
    assert mismatch.returncode != 0
    assert "Version mismatch for packages/core" in mismatch.stderr


@pytest.mark.parametrize(
    "workspace_path, package_name",
    [
        ("packages/core", "imednet"),
        ("packages/plugins-tui", "imednet-tui"),
    ],
)
def test_scoped_pypi_parity_checks_only_released_packages(
    monkeypatch: pytest.MonkeyPatch, workspace_path: str, package_name: str
) -> None:
    import verify_pypi_parity as vpp

    checked = []
    smoked = []
    extras_checked = []

    def verify(distributions, **kwargs):
        checked.extend(distribution.package_name for distribution in distributions)
        return []

    def verify_extras(version, **kwargs):
        extras_checked.append(version)
        return []

    def smoke(version, **kwargs):
        smoked.append(version)

    monkeypatch.setattr(vpp, "verify_pypi_parity", verify)
    monkeypatch.setattr(vpp, "verify_documented_extras_dry_run", verify_extras)
    monkeypatch.setattr(vpp, "run_quick_start_smoke_test", smoke)
    assert vpp.main(["--workspace-path", workspace_path]) == 0
    assert checked == [package_name]
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    expected_core = [manifest[workspace_path]] if package_name == "imednet" else []
    assert extras_checked == expected_core
    assert smoked == expected_core


@pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("jq") is None,
    reason="Bash and jq are required for verify-pypi-parity step execution",
)
def test_verify_pypi_parity_step_flags_for_partial_and_full_publish(
    release_workflow: dict,
    tmp_path: Path,
) -> None:
    """Verify verify-pypi-parity step passes core-only + --core-extras-only on companion failure and all packages on full success."""
    parity_step = next(
        s
        for s in release_workflow["jobs"]["verify-pypi-parity"]["steps"]
        if s.get("name") == "Verify PyPI Parity and Quick Start"
    )
    stub_repo = tmp_path / "stub_repo"
    (stub_repo / "scripts").mkdir(parents=True)
    args_log = tmp_path / "parity_args.json"
    (stub_repo / "scripts" / "verify_pypi_parity.py").write_text(
        f"""import json, sys
with open({str(args_log)!r}, "w", encoding="utf-8") as fh:
    json.dump(sys.argv[1:], fh)
""",
        encoding="utf-8",
    )

    def _run_step(
        packages_json: str,
        *,
        core_result: str,
        companions_result: str,
    ) -> list[str]:
        res = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", parity_step["run"]],
            cwd=stub_repo,
            env={
                **os.environ,
                "PACKAGES_JSON": packages_json,
                "CORE_RESULT": core_result,
                "COMPANIONS_RESULT": companions_result,
            },
            capture_output=True,
            text=True,
            check=True,
        )
        assert res.returncode == 0
        return json.loads(args_log.read_text(encoding="utf-8"))

    # Partial failure: publish-core succeeded, publish-companions failed -> core-only + --core-extras-only
    assert _run_step(
        '["core", "plugins-sinks", "plugins-tui"]',
        core_result="success",
        companions_result="failure",
    ) == ["--workspace-path", "packages/core", "--core-extras-only"]

    # Core-only release: publish-core succeeded, publish-companions skipped -> core-only + --core-extras-only
    assert _run_step(
        '["core"]',
        core_result="success",
        companions_result="skipped",
    ) == ["--workspace-path", "packages/core", "--core-extras-only"]

    # Full success: both succeeded -> all planned packages without --core-extras-only or --skip-extras-check
    assert _run_step(
        '["core", "plugins-sinks", "plugins-tui"]',
        core_result="success",
        companions_result="success",
    ) == [
        "--workspace-path",
        "packages/core",
        "--workspace-path",
        "packages/plugins-sinks",
        "--workspace-path",
        "packages/plugins-tui",
    ]

    # Companion-only release: publish-core skipped, publish-companions succeeded -> all planned companions
    assert _run_step(
        '["plugins-sinks", "plugins-tui"]',
        core_result="skipped",
        companions_result="success",
    ) == [
        "--workspace-path",
        "packages/plugins-sinks",
        "--workspace-path",
        "packages/plugins-tui",
    ]


def test_pypi_parity_workflows_and_script_contract(
    release_workflow: dict,
    pypi_parity_workflow: dict,
) -> None:
    """Verify post-release and scheduled PyPI parity workflows and verify_pypi_parity.py logic."""
    import verify_pypi_parity as vpp

    # Scheduled + manual PyPI parity workflow contract
    on_cfg = pypi_parity_workflow["on"]
    assert "schedule" in on_cfg
    assert "workflow_dispatch" in on_cfg
    assert pypi_parity_workflow["permissions"] == {}
    assert pypi_parity_workflow["concurrency"] == {
        "group": "${{ github.workflow }}-${{ github.ref }}",
        "cancel-in-progress": "false",
    }

    for label, job in (
        ("release.yml:verify-pypi-parity", release_workflow["jobs"]["verify-pypi-parity"]),
        ("pypi-parity.yml:verify-pypi-parity", pypi_parity_workflow["jobs"]["verify-pypi-parity"]),
    ):
        assert job["permissions"] == {"contents": "read"}, label
        steps = job["steps"]
        for step in steps:
            if "uses" in step:
                assert SHA_PINNED_ACTION_RE.match(step["uses"]), f"{label}: {step['uses']}"
                if step["uses"].startswith("astral-sh/setup-uv@"):
                    assert step["with"]["enable-cache"] == "false"
        runs = "\n".join(s.get("run", "") for s in steps if "run" in s)
        assert "python3 scripts/verify_pypi_parity.py" in runs, label

    assert release_workflow["jobs"]["verify-pypi-parity"]["needs"] == [
        "plan",
        "publish-companions",
        "publish-core",
    ]
    parity_if = " ".join(str(release_workflow["jobs"]["verify-pypi-parity"]["if"]).split())
    assert parity_if == (
        "always() && !cancelled() && "
        "needs.plan.result == 'success' && "
        "needs.plan.outputs.packages != '[]' && "
        "( needs.publish-core.result == 'success' || "
        "(needs.publish-companions.result == 'success' && needs.publish-core.result == 'skipped') )"
    )

    parity_step = next(
        s
        for s in release_workflow["jobs"]["verify-pypi-parity"]["steps"]
        if s.get("name") == "Verify PyPI Parity and Quick Start"
    )
    assert parity_step["env"] == {
        "PACKAGES_JSON": "${{ needs.plan.outputs.packages }}",
        "COMPANIONS_RESULT": "${{ needs.publish-companions.result }}",
        "CORE_RESULT": "${{ needs.publish-core.result }}",
    }
    assert (
        "python3 scripts/verify_pypi_parity.py --workspace-path packages/core --core-extras-only"
        in parity_step["run"]
    )
    assert "--skip-extras-check" not in parity_step["run"]

    scheduled_parity_step = next(
        s
        for s in pypi_parity_workflow["jobs"]["verify-pypi-parity"]["steps"]
        if s.get("name") == "Verify PyPI Parity and Quick Start"
    )
    assert (
        scheduled_parity_step["run"].strip()
        == "python3 scripts/verify_pypi_parity.py --workspace-path packages/core --core-extras-only"
    )

    # README quick start and core extras
    snippet = vpp.extract_readme_quick_start(ROOT / "README.md")
    assert "ImednetSDK(simulation_mode=True)" in snippet.code
    assert snippet.expected_output == "DEMO-STUDY: 1 subjects, 3 records"
    core_extras = vpp.extract_core_extras()
    assert core_extras == [
        "cli",
        "crypto",
        "duckdb",
        "export",
        "keyring",
        "mongodb",
        "neo4j",
        "snowflake",
        "tui",
    ]
    assert vpp.extract_standalone_core_extras() == ["cli", "crypto", "duckdb", "keyring"]

    # Manifest distribution loading
    distributions = vpp.load_expected_distributions(MANIFEST_PATH, RELEASE_PLEASE_CONFIG_PATH)
    assert len(distributions) == 5
    by_name = {d.package_name: d.version for d in distributions}
    assert set(by_name) == {
        "imednet",
        "imednet-workflows",
        "imednet-plugins-sinks",
        "apache-airflow-providers-imednet",
        "imednet-tui",
    }

    # Mock PyPI JSON API tests (200 match, 404 missing, version mismatch, retry recovery)
    mode_box: dict[str, object] = {"mode": "ok", "calls": 0}

    class _MockPyPIHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            mode_box["calls"] = int(mode_box["calls"]) + 1  # type: ignore[arg-type]
            parts = [p for p in self.path.split("/") if p]
            # /pypi/<name>/<version>/json
            pkg_name = parts[1] if len(parts) >= 4 else ""
            ver = parts[2] if len(parts) >= 4 else ""
            mode = mode_box["mode"]

            if mode == "missing_tui" and pkg_name == "imednet-tui":
                self.send_response(404)
                self.end_headers()
                return
            if mode == "flaky_once" and pkg_name == "imednet" and mode_box["calls"] == 1:
                self.send_response(404)
                self.end_headers()
                return

            returned_ver = "0.5.0" if (mode == "stale_core" and pkg_name == "imednet") else ver
            payload = json.dumps({"info": {"name": pkg_name, "version": returned_ver}}).encode(
                "utf-8"
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockPyPIHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}"

        # All 5 match -> 0 failures
        mode_box["mode"] = "ok"
        assert (
            vpp.main(
                [
                    "--pypi-base-url",
                    base_url,
                    "--retries",
                    "1",
                    "--retry-delay",
                    "0",
                    "--skip-smoke-test",
                ]
            )
            == 0
        )

        # Missing distribution -> non-zero
        mode_box["mode"] = "missing_tui"
        failures = vpp.verify_pypi_parity(
            distributions, pypi_base_url=base_url, retries=1, retry_delay=0
        )
        assert len(failures) == 1
        assert "imednet-tui" in failures[0] and "404" in failures[0]

        # Stale version in JSON payload -> non-zero
        mode_box["mode"] = "stale_core"
        failures = vpp.verify_pypi_parity(
            distributions, pypi_base_url=base_url, retries=1, retry_delay=0
        )
        assert len(failures) == 1
        assert "imednet" in failures[0] and "0.5.0" in failures[0]

        # Transient 404 recovers on retry
        mode_box["mode"] = "flaky_once"
        mode_box["calls"] = 0
        failures = vpp.verify_pypi_parity(
            distributions, pypi_base_url=base_url, retries=2, retry_delay=0
        )
        assert failures == []
    finally:
        server.shutdown()
        server.server_close()


def test_verify_documented_extras_dry_run_detects_backtracking_and_failures(
    tmp_path: Path,
) -> None:
    """Verify verify_documented_extras_dry_run fails on silent backtracking to 0.5.0 or pip failure."""
    import verify_pypi_parity as vpp

    stub_pip = tmp_path / "stub_pip.py"
    stub_pip.write_text(
        """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
req = args[-1]
report_idx = args.index("--report") + 1
report_path = Path(args[report_idx])
mode = os.environ.get("STUB_PIP_MODE", "ok")

if mode == "fail_export" and req == "imednet[export]":
    print("ERROR: Could not find a version that satisfies imednet-workflows", file=sys.stderr)
    sys.exit(1)

resolved_version = "0.5.0" if (mode == "backtrack_export" and req == "imednet[export]") else "2.1.0"
report_path.write_text(
    json.dumps({"install": [{"metadata": {"name": "imednet", "version": resolved_version}}]}),
    encoding="utf-8",
)
""",
        encoding="utf-8",
    )

    pip_cmd = [sys.executable, str(stub_pip)]

    # Matching manifest version passes
    os.environ["STUB_PIP_MODE"] = "ok"
    try:
        assert (
            vpp.verify_documented_extras_dry_run(
                "2.1.0",
                extras=["cli", "export", "mongodb"],
                pip_command=pip_cmd,
            )
            == []
        )

        # Silent backtracking to 0.5.0 fails
        os.environ["STUB_PIP_MODE"] = "backtrack_export"
        backtrack_failures = vpp.verify_documented_extras_dry_run(
            "2.1.0",
            extras=["cli", "export", "mongodb"],
            pip_command=pip_cmd,
        )
        assert len(backtrack_failures) == 1
        assert "imednet[export]" in backtrack_failures[0]
        assert "0.5.0" in backtrack_failures[0]
        assert "2.1.0" in backtrack_failures[0]

        # Non-zero pip exit fails
        os.environ["STUB_PIP_MODE"] = "fail_export"
        pip_failures = vpp.verify_documented_extras_dry_run(
            "2.1.0",
            extras=["cli", "export"],
            pip_command=pip_cmd,
        )
        assert len(pip_failures) == 1
        assert "imednet[export]" in pip_failures[0]
        assert "imednet-workflows" in pip_failures[0]

        # --core-extras-only excludes companion-backed extras (export, mongodb, neo4j, snowflake, tui)
        # so companion failure on 'export' does not fail standalone core extras verification
        assert (
            vpp.verify_documented_extras_dry_run(
                "2.1.0",
                core_extras_only=True,
                pip_command=pip_cmd,
            )
            == []
        )
    finally:
        os.environ.pop("STUB_PIP_MODE", None)


def test_verify_pypi_parity_core_extras_only_flag_and_filtering(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify --core-extras-only filters to standalone core extras and forwards via main()."""
    import verify_pypi_parity as vpp

    seen_reqs: list[str] = []
    stub_pip = tmp_path / "stub_pip.py"
    req_log = tmp_path / "reqs.json"
    stub_pip.write_text(
        f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path

args = sys.argv[1:]
req = args[-1]
report_path = Path(args[args.index("--report") + 1])
log_path = Path({str(req_log)!r})
items = json.loads(log_path.read_text(encoding="utf-8")) if log_path.exists() else []
items.append(req)
log_path.write_text(json.dumps(items), encoding="utf-8")
report_path.write_text(
    json.dumps({{"install": [{{"metadata": {{"name": "imednet", "version": "2.2.0"}}}}]}}),
    encoding="utf-8",
)
""",
        encoding="utf-8",
    )

    assert (
        vpp.verify_documented_extras_dry_run(
            "2.2.0",
            core_extras_only=True,
            pip_command=[sys.executable, str(stub_pip)],
        )
        == []
    )
    seen_reqs = json.loads(req_log.read_text(encoding="utf-8"))
    assert seen_reqs == [
        "imednet[cli]",
        "imednet[crypto]",
        "imednet[duckdb]",
        "imednet[keyring]",
    ]

    # Passing only companion extras with core_extras_only=True fails closed
    with pytest.raises(ValueError, match="No standalone core extras remained"):
        vpp.verify_documented_extras_dry_run(
            "2.2.0",
            extras=["export", "mongodb", "neo4j", "snowflake", "tui"],
            core_extras_only=True,
            pip_command=[sys.executable, str(stub_pip)],
        )

    # CLI flag --core-extras-only forwards core_extras_only=True into verify_documented_extras_dry_run
    captured_kwargs: list[dict[str, object]] = []
    monkeypatch.setattr(vpp, "verify_pypi_parity", lambda distributions, **kwargs: [])
    monkeypatch.setattr(
        vpp,
        "verify_documented_extras_dry_run",
        lambda version, **kwargs: captured_kwargs.append(kwargs) or [],
    )
    monkeypatch.setattr(vpp, "run_quick_start_smoke_test", lambda version, **kwargs: "ok")

    assert vpp.main(["--workspace-path", "packages/core", "--core-extras-only"]) == 0
    assert len(captured_kwargs) == 1
    assert captured_kwargs[0]["core_extras_only"] is True


def test_run_quick_start_smoke_test_runs_cli_commands_with_isolated_home(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify run_quick_start_smoke_test runs offline CLI quickstart commands with isolated HOME/XDG_CONFIG_HOME."""
    import verify_pypi_parity as vpp

    cli_calls: list[tuple[list[str], dict[str, str], Path]] = []
    fail_on_cmd: list[str] = []

    def fake_which(name: str) -> str | None:
        return "/usr/bin/uv" if name == "uv" else shutil.which(name)

    def fake_run(
        cmd: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        assert cwd is not None
        if cmd[:2] == ["/usr/bin/uv", "venv"]:
            venv_dir = Path(cmd[2])
            (venv_dir / "bin").mkdir(parents=True, exist_ok=True)
            (venv_dir / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
            (venv_dir / "bin" / "imednet").write_text("#!/bin/sh\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:3] == ["/usr/bin/uv", "pip", "install"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[0].endswith("/python"):
            return subprocess.CompletedProcess(cmd, 0, "DEMO-STUDY: 1 subjects, 3 records\n", "")
        if cmd[0].endswith("/imednet"):
            assert env is not None
            cli_calls.append((cmd[1:], env, cwd))
            if fail_on_cmd and cmd[1:] == fail_on_cmd:
                return subprocess.CompletedProcess(cmd, 2, "", "No such command")
            return subprocess.CompletedProcess(cmd, 0, "ok\n", "")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(vpp.shutil, "which", fake_which)
    monkeypatch.setattr(vpp.subprocess, "run", fake_run)
    monkeypatch.setenv("IMEDNET_API_KEY", "should-be-stripped")

    output = vpp.run_quick_start_smoke_test("2.2.0", readme_path=ROOT / "README.md")
    assert output == "DEMO-STUDY: 1 subjects, 3 records"
    assert [args for args, _, _ in cli_calls] == [
        ["profile", "add", "demo", "--simulation-mode", "--study-key", "DEMO-STUDY", "--use"],
        ["studies", "use", "DEMO-STUDY"],
        ["--no-interactive", "studies", "list"],
        ["auth", "status"],
    ]
    for _, env, cwd in cli_calls:
        assert env["HOME"] == str(cwd)
        assert env["XDG_CONFIG_HOME"] == str(cwd)
        assert "IMEDNET_API_KEY" not in env

    # Non-zero CLI exit code fails smoke test
    cli_calls.clear()
    fail_on_cmd[:] = ["auth", "status"]
    with pytest.raises(
        RuntimeError, match=r"CLI quick start command 'imednet auth status' exited with code 2"
    ):
        vpp.run_quick_start_smoke_test("2.2.0", readme_path=ROOT / "README.md")


def _validate_dependabot_config(config: dict) -> None:
    """Validate Dependabot uses the uv ecosystem at root with weekly grouping and no root pip."""
    assert str(config.get("version")) == "2"
    updates = config.get("updates")
    assert isinstance(updates, list) and updates, "Dependabot updates list must be non-empty"

    unscoped_root_pip_entries = [
        entry
        for entry in updates
        if entry.get("package-ecosystem") == "pip"
        and (entry.get("directory") == "/" or "/" in (entry.get("directories") or []))
        and not entry.get("allow")
    ]
    assert not unscoped_root_pip_entries, (
        "Dependabot must not use an unscoped package-ecosystem: 'pip' at root '/'"
    )

    uv_entries = [entry for entry in updates if entry.get("package-ecosystem") == "uv"]
    assert len(uv_entries) == 1, "Dependabot must define a single 'uv' ecosystem entry"
    uv_entry = uv_entries[0]
    assert uv_entry.get("directory") == "/"
    assert uv_entry.get("schedule", {}).get("interval") == "weekly"
    assert uv_entry.get("groups", {}).get("dependencies", {}).get("patterns") == ["*"]

    gha_entries = [entry for entry in updates if entry.get("package-ecosystem") == "github-actions"]
    assert len(gha_entries) == 1, "Dependabot must define a 'github-actions' ecosystem entry"
    gha_entry = gha_entries[0]
    assert gha_entry.get("directory") == "/"
    assert gha_entry.get("schedule", {}).get("interval") == "weekly"
    assert gha_entry.get("groups", {}).get("actions", {}).get("patterns") == ["*"]


def _validate_pre_commit_sha_pinning(raw_yaml: str) -> None:
    """Validate all external pre-commit repos use 40-char lowercase hex SHAs with tag comments."""
    config = yaml.load(raw_yaml, Loader=yaml.BaseLoader)
    repos = config.get("repos")
    assert isinstance(repos, list) and repos, ".pre-commit-config.yaml must define repos"

    external_repos = [repo for repo in repos if repo.get("repo") != "local"]
    assert external_repos, ".pre-commit-config.yaml must define external hook repos"

    for repo in external_repos:
        rev = str(repo.get("rev", ""))
        assert COMMIT_SHA_RE.fullmatch(rev), (
            f"External pre-commit repo '{repo.get('repo')}' must pin a 40-char lowercase hex SHA, "
            f"got: {rev!r}"
        )
        rev_line_re = re.compile(
            rf"^\s*rev:\s*{re.escape(rev)}\s+#\s*(?:frozen:\s*)?v\d+\.\d+\.\d+\b",
            re.MULTILINE,
        )
        assert rev_line_re.search(raw_yaml), (
            f"External pre-commit repo '{repo.get('repo')}' rev {rev} must include an inline "
            "version tag comment (e.g. '# frozen: vX.Y.Z')"
        )


def test_dependabot_uses_uv_ecosystem_and_rejects_root_pip() -> None:
    """Verify .github/dependabot.yml uses uv for the workspace and rejects root pip configs."""
    config = yaml.load(DEPENDABOT_CONFIG_PATH.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    _validate_dependabot_config(config)

    # Confirm workspace manifest and uv.lock cover root and all five published packages
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["tool"]["uv"]["workspace"]["members"] == ["packages/*"]
    uv_lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    assert set(uv_lock["manifest"]["members"]) == {
        "imednet-workspace",
        "imednet",
        "imednet-workflows",
        "imednet-plugins-sinks",
        "apache-airflow-providers-imednet",
        "imednet-tui",
    }

    # Negative check: reject root pip configuration
    bad_pip_config = {
        "version": "2",
        "updates": [
            {
                "package-ecosystem": "pip",
                "directory": "/",
                "schedule": {"interval": "weekly"},
                "groups": {"dependencies": {"patterns": ["*"]}},
            },
            {
                "package-ecosystem": "github-actions",
                "directory": "/",
                "schedule": {"interval": "weekly"},
                "groups": {"actions": {"patterns": ["*"]}},
            },
        ],
    }
    with pytest.raises(AssertionError, match="pip"):
        _validate_dependabot_config(bad_pip_config)

    # Negative check: reject missing uv entry
    missing_uv_config = {
        "version": "2",
        "updates": [
            {
                "package-ecosystem": "github-actions",
                "directory": "/",
                "schedule": {"interval": "weekly"},
                "groups": {"actions": {"patterns": ["*"]}},
            },
        ],
    }
    with pytest.raises(AssertionError, match="uv"):
        _validate_dependabot_config(missing_uv_config)


def test_pre_commit_external_hooks_are_sha_pinned_and_rejects_mutable_tags() -> None:
    """Verify external pre-commit hooks use 40-char commit SHAs and reject mutable git tags."""
    raw_yaml = PRE_COMMIT_CONFIG_PATH.read_text(encoding="utf-8")
    _validate_pre_commit_sha_pinning(raw_yaml)

    config = yaml.load(raw_yaml, Loader=yaml.BaseLoader)
    external_urls = {repo["repo"] for repo in config["repos"] if repo.get("repo") != "local"}
    assert external_urls == {
        "https://github.com/pre-commit/pre-commit-hooks",
        "https://github.com/Yelp/detect-secrets",
    }

    # Negative checks: reject mutable tags, uppercase SHAs, and missing inline tag comments
    mutable_tag_yaml = """
repos:
  - repo: https://github.com/pre-commit/pre-commit-hooks
    rev: v5.0.0
    hooks:
      - id: trailing-whitespace
"""
    with pytest.raises(AssertionError, match="40-char lowercase hex SHA"):
        _validate_pre_commit_sha_pinning(mutable_tag_yaml)

    missing_comment_yaml = """
repos:
  - repo: https://github.com/pre-commit/pre-commit-hooks
    rev: cef0300fd0fc4d2a87a85fa2093c6b283ea36f4b
    hooks:
      - id: trailing-whitespace
"""
    with pytest.raises(AssertionError, match="inline version tag comment"):
        _validate_pre_commit_sha_pinning(missing_comment_yaml)


def test_pre_commit_autoupdate_workflow_is_hardened(tmp_path: Path) -> None:
    """Verify scheduled pre-commit autoupdate workflow is SHA-pinned and least-privilege."""
    wf = yaml.load(
        PRE_COMMIT_AUTOUPDATE_WORKFLOW_PATH.read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )
    on_cfg = wf["on"]
    assert "schedule" in on_cfg and len(on_cfg["schedule"]) >= 1
    assert "workflow_dispatch" in on_cfg
    assert wf.get("permissions") == {}

    job = wf["jobs"]["autoupdate"]
    assert job["environment"] == "release-please"
    assert job["permissions"] == {
        "contents": "write",
        "pull-requests": "write",
    }

    steps = job["steps"]
    action_uses = []
    for step in steps:
        assert "continue-on-error" not in step, (
            f"Step '{step.get('name')}' must not set continue-on-error"
        )
        if "uses" in step:
            assert SHA_PINNED_ACTION_RE.match(step["uses"]), (
                f"Action '{step['uses']}' must be pinned to a 40-char commit SHA"
            )
            action_uses.append(step["uses"])
            if step["uses"].startswith("actions/checkout@"):
                assert step.get("with", {}).get("persist-credentials") == "false"

    assert any(u.startswith("peter-evans/create-pull-request@") for u in action_uses)
    runs = "\n".join(s.get("run", "") for s in steps if "run" in s)
    assert "pre-commit autoupdate --freeze" in runs

    check_idx = next(i for i, s in enumerate(steps) if s.get("id") == "check-app-creds")
    token_idx = next(i for i, s in enumerate(steps) if s.get("id") == "app-token")
    pr_idx = next(
        i
        for i, s in enumerate(steps)
        if s.get("uses", "").startswith("peter-evans/create-pull-request@")
    )
    assert check_idx < token_idx < pr_idx

    check_step = steps[check_idx]
    assert check_step["env"] == {
        "APP_CLIENT_ID": "${{ secrets.RELEASE_PLEASE_CLIENT_ID }}",
        "APP_PRIVATE_KEY": "${{ secrets.RELEASE_PLEASE_PRIVATE_KEY }}",
    }
    assert "${{" not in check_step["run"]

    if shutil.which("bash") is not None:
        for idx, (client_id, private_key, expected) in enumerate(
            (
                ("Iv23liExampleClientId", "test-key-material", "configured=true"),
                ("", "test-key-material", "configured=false"),
                ("Iv23liExampleClientId", "", "configured=false"),
                ("", "", "configured=false"),
                ("   ", "test-key-material", "configured=false"),
                ("Iv23liExampleClientId", " \t\n ", "configured=false"),
            )
        ):
            gh_output = tmp_path / f"github_output_{idx}"
            gh_output.write_text("", encoding="utf-8")
            result = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", check_step["run"]],
                env={
                    **os.environ,
                    "APP_CLIENT_ID": client_id,
                    "APP_PRIVATE_KEY": private_key,
                    "GITHUB_OUTPUT": str(gh_output),
                },
                capture_output=True,
                text=True,
                check=False,
            )
            assert result.returncode == 0, result.stderr
            assert gh_output.read_text(encoding="utf-8").strip() == expected
            assert "test-key-material" not in result.stdout + result.stderr

    token_step = steps[token_idx]
    assert token_step["if"] == "${{ steps.check-app-creds.outputs.configured == 'true' }}"
    assert token_step["uses"].startswith("actions/create-github-app-token@")
    token_with = token_step["with"]
    assert "app-id" not in token_with
    assert token_with["client-id"] == "${{ secrets.RELEASE_PLEASE_CLIENT_ID }}"
    assert token_with["private-key"] == "${{ secrets.RELEASE_PLEASE_PRIVATE_KEY }}"
    assert token_with["owner"] == "${{ github.repository_owner }}"
    assert token_with["repositories"] == "${{ github.event.repository.name }}"
    permission_inputs = {k: v for k, v in token_with.items() if k.startswith("permission-")}
    assert permission_inputs == {
        "permission-contents": "write",
        "permission-pull-requests": "write",
    }

    pr_step = steps[pr_idx]
    assert pr_step["with"]["token"] == "${{ steps.app-token.outputs.token || github.token }}"


def test_release_please_config_orders_core_last_and_curates_changelog_sections() -> None:
    """Verify release-please-config.json lists packages/core last and curates changelog-sections."""
    config = json.loads(RELEASE_PLEASE_CONFIG_PATH.read_text(encoding="utf-8"))
    package_order = list(config["packages"].keys())
    assert package_order[-1] == "packages/core"
    assert len(package_order) == 5

    sections = config.get("changelog-sections")
    assert isinstance(sections, list) and sections
    by_type = {entry["type"]: entry for entry in sections}

    for visible_type in ("feat", "fix", "perf", "revert"):
        assert visible_type in by_type, f"Missing visible changelog section for {visible_type!r}"
        assert by_type[visible_type].get("hidden") is not True

    for hidden_type in ("chore", "ci", "test", "refactor", "style", "build", "docs"):
        assert hidden_type in by_type, f"Missing hidden changelog section for {hidden_type!r}"
        assert by_type[hidden_type].get("hidden") is True


@pytest.mark.skipif(shutil.which("bash") is None, reason="Bash is required for script execution")
def test_release_please_enforces_core_latest_badge_and_migration_notes(
    release_please_workflow: dict,
    tmp_path: Path,
) -> None:
    """Verify post-release step pins core Latest on full/plugin-only releases and prepends migration notes."""
    steps = release_please_workflow["jobs"]["release-please"]["steps"]
    step_ids = [s.get("id") for s in steps]
    assert (
        step_ids.index("release")
        < step_ids.index("resolve-release-ref")
        < step_ids.index("checkout-released-ref")
        < step_ids.index("enforce-latest-release")
    )

    checkout_step = next(s for s in steps if s.get("id") == "checkout-released-ref")
    assert checkout_step["if"] == "${{ steps.release.outputs.releases_created == 'true' }}"
    assert SHA_PINNED_ACTION_RE.match(checkout_step["uses"])
    assert checkout_step["with"]["ref"] == "${{ steps.resolve-release-ref.outputs.release_ref }}"
    assert checkout_step["with"]["persist-credentials"] == "false"

    enforce_step = next(s for s in steps if s.get("id") == "enforce-latest-release")
    assert enforce_step["if"] == "${{ steps.release.outputs.releases_created == 'true' }}"
    assert enforce_step["env"] == {
        "GH_TOKEN": "${{ steps.app-token.outputs.token }}",
        "PATHS_RELEASED": "${{ steps.release.outputs.paths_released }}",
        "RELEASE_OUTPUTS": "${{ toJSON(steps.release.outputs) }}",
    }
    assert "${{" not in enforce_step["run"]
    assert "scripts/manage_github_releases.py" in enforce_step["run"]

    state_file = tmp_path / "gh_releases_state.json"
    calls_log = tmp_path / "gh_calls.jsonl"
    bin_dir = tmp_path / "stub_gh_bin"
    bin_dir.mkdir()
    stub_gh = bin_dir / "gh"
    stub_gh.write_text(
        f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path

state_path = Path({str(state_file)!r})
log_path = Path({str(calls_log)!r})
args = sys.argv[1:]
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

state = json.loads(state_path.read_text(encoding="utf-8"))
if args[:2] == ["release", "list"]:
    print(json.dumps(state["releases"]))
    sys.exit(0)
if args[:2] == ["release", "view"]:
    tag = args[2]
    body = state["bodies"].get(tag, "")
    print(json.dumps({{"body": body}}))
    sys.exit(0)
if args[:2] == ["release", "edit"]:
    tag = args[2]
    if "--latest" in args:
        for rel in state["releases"]:
            rel["isLatest"] = rel["tagName"] == tag
    if "--latest=false" in args:
        for rel in state["releases"]:
            if rel["tagName"] == tag:
                rel["isLatest"] = False
    if "--notes-file" in args:
        notes_idx = args.index("--notes-file") + 1
        state["bodies"][tag] = Path(args[notes_idx]).read_text(encoding="utf-8")
    state_path.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)
sys.exit(1)
""",
        encoding="utf-8",
    )
    stub_gh.chmod(0o755)

    def _run_enforce(
        paths_released: str, release_outputs: dict[str, str]
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-euo", "pipefail", "-c", enforce_step["run"]],
            cwd=ROOT,
            env={
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "GH_TOKEN": "ephemeral-token",
                "GITHUB_REPOSITORY": "fderuiter/imednet-toolkit",
                "PATHS_RELEASED": paths_released,
                "RELEASE_OUTPUTS": json.dumps(release_outputs),
            },
            capture_output=True,
            text=True,
            check=True,
        )

    # Scenario 1: Full release (core + plugins-tui) where plugins-tui initially took Latest
    state_file.write_text(
        json.dumps(
            {
                "releases": [
                    {
                        "tagName": "imednet-tui-v1.1.0",
                        "isLatest": True,
                        "isDraft": False,
                        "isPrerelease": False,
                    },
                    {
                        "tagName": "imednet-v2.0.0",
                        "isLatest": False,
                        "isDraft": False,
                        "isPrerelease": False,
                    },
                ],
                "bodies": {
                    "imednet-v2.0.0": "### Features\n\n* add dual-protocol study_context\n",
                },
            }
        ),
        encoding="utf-8",
    )
    _run_enforce(
        '["packages/plugins-tui", "packages/core"]',
        {
            "packages/plugins-tui--tag_name": "imednet-tui-v1.1.0",
            "packages/core--tag_name": "imednet-v2.0.0",
        },
    )
    updated_state = json.loads(state_file.read_text(encoding="utf-8"))
    by_tag = {r["tagName"]: r for r in updated_state["releases"]}
    assert by_tag["imednet-v2.0.0"]["isLatest"] is True
    assert by_tag["imednet-tui-v1.1.0"]["isLatest"] is False
    updated_body = updated_state["bodies"]["imednet-v2.0.0"]
    assert updated_body.startswith("## Migration Notes (v1.x to v2.0.0)")
    assert ">=3.12,<3.15" in updated_body
    assert "study_context" in updated_body

    # Running a second time is idempotent (does not duplicate migration notes)
    _run_enforce(
        '["packages/core"]',
        {"packages/core--tag_name": "imednet-v2.0.0"},
    )
    idempotent_body = json.loads(state_file.read_text(encoding="utf-8"))["bodies"]["imednet-v2.0.0"]
    assert idempotent_body.count("## Migration Notes (v1.x to v2.0.0)") == 1

    # Scenario 2: Plugin-only release (imednet-tui-v1.1.1) must NOT displace imednet-v2.0.0 as Latest
    state_file.write_text(
        json.dumps(
            {
                "releases": [
                    {
                        "tagName": "imednet-tui-v1.1.1",
                        "isLatest": True,
                        "isDraft": False,
                        "isPrerelease": False,
                    },
                    {
                        "tagName": "imednet-v2.0.0",
                        "isLatest": False,
                        "isDraft": False,
                        "isPrerelease": False,
                    },
                    {
                        "tagName": "imednet-v1.1.0",
                        "isLatest": False,
                        "isDraft": False,
                        "isPrerelease": False,
                    },
                ],
                "bodies": {},
            }
        ),
        encoding="utf-8",
    )
    _run_enforce(
        '["packages/plugins-tui"]',
        {"packages/plugins-tui--tag_name": "imednet-tui-v1.1.1"},
    )
    plugin_only_state = json.loads(state_file.read_text(encoding="utf-8"))
    plugin_by_tag = {r["tagName"]: r for r in plugin_only_state["releases"]}
    assert plugin_by_tag["imednet-v2.0.0"]["isLatest"] is True
    assert plugin_by_tag["imednet-tui-v1.1.1"]["isLatest"] is False
    assert plugin_by_tag["imednet-v1.1.0"]["isLatest"] is False

    # Scenario 3: Manual remediation (--sync-release imednet-v2.0.0) syncs remediated changelog and pins Latest
    state_file.write_text(
        json.dumps(
            {
                "releases": [
                    {
                        "tagName": "imednet-tui-v1.1.0",
                        "isLatest": True,
                        "isDraft": False,
                        "isPrerelease": False,
                    },
                    {
                        "tagName": "imednet-v2.0.0",
                        "isLatest": False,
                        "isDraft": False,
                        "isPrerelease": False,
                    },
                ],
                "bodies": {"imednet-v2.0.0": "### \ufffd BREAKING CHANGES"},
            }
        ),
        encoding="utf-8",
    )
    subprocess.run(
        [
            sys.executable,
            "scripts/manage_github_releases.py",
            "--repo",
            "fderuiter/imednet-toolkit",
            "--sync-release",
            "imednet-v2.0.0",
        ],
        cwd=ROOT,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "GH_TOKEN": "ephemeral-token",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    synced_state = json.loads(state_file.read_text(encoding="utf-8"))
    synced_by_tag = {r["tagName"]: r for r in synced_state["releases"]}
    assert synced_by_tag["imednet-v2.0.0"]["isLatest"] is True
    assert synced_by_tag["imednet-tui-v1.1.0"]["isLatest"] is False
    synced_body = synced_state["bodies"]["imednet-v2.0.0"]
    assert "\ufffd" not in synced_body
    assert "compare/imednet-v1.1.0...imednet-v2.0.0" in synced_body
    assert ">=3.12,<3.15" in synced_body
    assert "study_context" in synced_body


def test_release_notes_validation_rejects_fffd_and_broken_compare_links() -> None:
    """Verify CI runs release-notes validation, core changelog is remediated, and invalid notes fail."""
    import validate_release_notes as vrn
    from scripts import run_fast_hygiene_checks

    # CI and main-assurance fast-checks fetch full history (including tags) and run
    # run_fast_hygiene_checks.py, which invokes validate_release_notes.py
    for wf_path in (CI_WORKFLOW_PATH, MAIN_ASSURANCE_WORKFLOW_PATH):
        wf = yaml.load(wf_path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        fast_steps = wf["jobs"]["fast-checks"]["steps"]
        checkout_step = next(
            s for s in fast_steps if str(s.get("uses", "")).startswith("actions/checkout@")
        )
        assert checkout_step.get("with", {}).get("fetch-depth") == "0", wf_path.name
        fast_runs = "\n".join(s.get("run", "") for s in fast_steps if "run" in s)
        assert "python scripts/run_fast_hygiene_checks.py" in fast_runs, wf_path.name

    hygiene_scripts = [cmd[-1] for _, cmd in run_fast_hygiene_checks.build_script_commands()]
    assert "scripts/validate_release_notes.py" in hygiene_scripts

    # Repository changelogs and checked-in release notes pass cleanly.
    # Shallow CI test checkouts (fetch-depth: 1) do not fetch git tags; run full tag-backed
    # validation when tags are present and always verify UTF-8 cleanliness across all files.
    live_tags = (
        vrn.get_git_tags(ROOT) if shutil.which("git") and (ROOT / ".git").exists() else set()
    )
    if live_tags:
        assert vrn.validate_repository_release_notes(ROOT) == []
    else:
        files_to_scan = [
            *(p for p in [ROOT / "CHANGELOG.md"] if p.is_file()),
            *sorted(ROOT.glob("packages/*/CHANGELOG.md")),
            *sorted((ROOT / ".github" / "release-notes").glob("*.md")),
        ]
        for changelog_file in files_to_scan:
            assert (
                vrn.check_replacement_chars(
                    changelog_file.read_text(encoding="utf-8"),
                    changelog_file.relative_to(ROOT).as_posix(),
                )
                == []
            )

    # Core CHANGELOG.md 2.0.0 section has fixed compare link, zero U+FFFD, and migration notes
    core_changelog = (ROOT / "packages" / "core" / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "\ufffd" not in core_changelog
    core_2_0 = vrn.extract_version_changelog_section(core_changelog, "2.0.0")
    assert "compare/imednet-v1.1.0...imednet-v2.0.0" in core_2_0
    assert "compare/imednet-v1.2.0...imednet-v2.0.0" not in core_2_0
    assert ">=3.12,<3.15" in core_2_0
    assert "study_context" in core_2_0
    assert "`ctx`" in core_2_0

    # Rejects U+FFFD replacement character
    fffd_errors = vrn.check_replacement_chars("### \ufffd BREAKING CHANGES\n", "release.md")
    assert len(fffd_errors) == 1
    assert "U+FFFD" in fffd_errors[0]

    # Rejects non-existent compare base and head tags
    existing_tags = {"imednet-v1.1.0", "imednet-v2.0.0"}
    broken_base = (
        "## [2.0.0](https://github.com/fderuiter/imednet-toolkit/compare/"
        "imednet-v1.2.0...imednet-v2.0.0) (2026-12-13)\n"
    )
    base_errors = vrn.validate_compare_links(broken_base, "CHANGELOG.md", existing_tags)
    assert len(base_errors) == 1
    assert "imednet-v1.2.0" in base_errors[0]

    # Accepts valid compare link where both tags exist
    valid_link = (
        "## [2.0.0](https://github.com/fderuiter/imednet-toolkit/compare/"
        "imednet-v1.1.0...imednet-v2.0.0) (2026-12-13)\n"
    )
    assert vrn.validate_compare_links(valid_link, "CHANGELOG.md", existing_tags) == []

    # Accepts pending Release PR head tag when it matches expected manifest version > base
    pending_pr = (
        "## [2.1.0](https://github.com/fderuiter/imednet-toolkit/compare/"
        "imednet-v2.0.0...imednet-v2.1.0) (2026-12-20)\n"
    )
    assert (
        vrn.validate_compare_links(
            pending_pr,
            "CHANGELOG.md",
            existing_tags,
            expected_unreleased_head="imednet-v2.1.0",
        )
        == []
    )
    # Rejects unapproved head tag not matching manifest or existing tags
    bad_head_errors = vrn.validate_compare_links(
        pending_pr,
        "CHANGELOG.md",
        existing_tags,
        expected_unreleased_head="imednet-v2.0.0",
    )
    assert len(bad_head_errors) == 1
    assert "imednet-v2.1.0" in bad_head_errors[0]


def test_generate_sbom_is_deterministic_and_validates_cyclonedx_structure(tmp_path: Path) -> None:
    """Verify scripts/generate_sbom.py emits deterministic CycloneDX 1.5 JSON and fails on invalid SBOMs."""
    import hashlib
    import io
    import tarfile
    import zipfile

    import generate_sbom as gsbom

    tui_data = tomllib.loads(
        (ROOT / "packages" / "plugins-tui" / "pyproject.toml").read_text(encoding="utf-8")
    )
    pkg_name = tui_data["project"]["name"]
    pkg_version = tui_data["project"]["version"]

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    wheel_name = f"{pkg_name.replace('-', '_')}-{pkg_version}-py3-none-any.whl"
    sdist_name = f"{pkg_name.replace('-', '_')}-{pkg_version}.tar.gz"
    wheel_path = dist_dir / wheel_name
    sdist_path = dist_dir / sdist_name

    metadata_text = (
        f"Metadata-Version: 2.3\n"
        f"Name: {pkg_name}\n"
        f"Version: {pkg_version}\n"
        f"Summary: Synthetic TUI test distribution\n"
        f"Requires-Python: >=3.12,<3.15\n"
    )
    with zipfile.ZipFile(wheel_path, "w") as zf:
        zf.writestr(f"{pkg_name.replace('-', '_')}-{pkg_version}.dist-info/METADATA", metadata_text)

    with tarfile.open(sdist_path, "w:gz") as tf:
        payload = metadata_text.encode("utf-8")
        info = tarfile.TarInfo(name=f"{pkg_name.replace('-', '_')}-{pkg_version}/PKG-INFO")
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))

    out_a = tmp_path / "first.cdx.json"
    out_b = tmp_path / "second.cdx.json"
    assert (
        gsbom.main(
            [
                "--package",
                "plugins-tui",
                "--dist-dir",
                str(dist_dir),
                "--lockfile",
                str(ROOT / "uv.lock"),
                "--output",
                str(out_a),
            ]
        )
        == 0
    )
    assert (
        gsbom.main(
            [
                "--package",
                "plugins-tui",
                "--dist-dir",
                str(dist_dir),
                "--lockfile",
                str(ROOT / "uv.lock"),
                "--output",
                str(out_b),
            ]
        )
        == 0
    )

    raw_a = out_a.read_text(encoding="utf-8")
    raw_b = out_b.read_text(encoding="utf-8")
    assert raw_a == raw_b

    sbom = json.loads(raw_a)
    assert sbom["bomFormat"] == "CycloneDX"
    assert sbom["specVersion"] == "1.5"
    assert sbom["version"] == 1
    assert sbom["serialNumber"].startswith("urn:uuid:")
    assert sbom["metadata"]["component"]["name"] == pkg_name
    assert sbom["metadata"]["component"]["version"] == pkg_version
    assert sbom["metadata"]["component"]["purl"] == f"pkg:pypi/{pkg_name}@{pkg_version}"

    ext_hashes = {
        ref["url"]: ref["hashes"][0]["content"]
        for ref in sbom["metadata"]["component"]["externalReferences"]
    }
    assert ext_hashes[wheel_name] == hashlib.sha256(wheel_path.read_bytes()).hexdigest()
    assert ext_hashes[sdist_name] == hashlib.sha256(sdist_path.read_bytes()).hexdigest()

    comp_names = {c["name"] for c in sbom["components"]}
    assert "imednet" in comp_names
    assert "textual" in comp_names
    assert sbom["dependencies"]

    # Negative validation checks
    broken_empty = {**sbom, "components": []}
    with pytest.raises(gsbom.SbomError, match="non-empty"):
        gsbom.validate_sbom(broken_empty)

    broken_format = {**sbom, "bomFormat": "SPDX"}
    with pytest.raises(gsbom.SbomError, match="bomFormat"):
        gsbom.validate_sbom(broken_format)

    with pytest.raises(gsbom.SbomError, match="hash mismatch"):
        gsbom.validate_sbom(sbom, expected_dist_hashes={wheel_name: "0" * 64})


def test_release_workflow_sbom_generation_attestation_and_permissions(
    release_workflow: dict,
) -> None:
    """Verify release.yml generates CycloneDX SBOMs, SHA-pins actions/attest, and preserves least-privilege."""
    assert release_workflow.get("permissions") == {}
    jobs = release_workflow["jobs"]

    # Build job generates & validates SBOM without unpinned pip install and covers *.cdx.json in SHA256SUMS
    build_steps = jobs["build"]["steps"]
    build_names = [s.get("name") for s in build_steps]
    verify_idx = build_names.index("Verify Wheel Bounds and SPI Compatibility")
    sbom_idx = build_names.index("Generate and Validate CycloneDX SBOM")
    upload_idx = build_names.index("Upload Package Artifact")
    assert verify_idx < sbom_idx < upload_idx

    sbom_step = build_steps[sbom_idx]
    assert sbom_step.get("env") == {"PACKAGE": "${{ matrix.package }}"}
    assert "${{" not in sbom_step["run"]
    assert "pip install" not in sbom_step["run"]
    assert "python scripts/generate_sbom.py" in sbom_step["run"]
    assert "sha256sum ./*.whl ./*.tar.gz ./*.cdx.json" in sbom_step["run"]
    assert "sha256sum --check --strict SHA256SUMS" in sbom_step["run"]

    # verify-consumption keeps dist/ clean of non-distribution files
    consumption_stage = next(
        s
        for s in jobs["verify-consumption"]["steps"]
        if s.get("name") == "Verify Artifact Checksums and Stage Distributions"
    )
    assert 'cp "$dir"/*.whl "$dir"/*.tar.gz dist/' in consumption_stage["run"]
    assert ".cdx.json" not in consumption_stage["run"]

    # Both publish jobs preserve exact permissions, SHA-pin actions/attest behind already_published gate,
    # keep dist/ clean for PyPI, and upload SBOM alongside SHA256SUMS with 90-day retention
    expected_gate = "steps.pypi-check.outputs.already_published != 'true'"
    for job_id in ("publish-companions", "publish-core"):
        job = jobs[job_id]
        assert job["permissions"] == {
            "id-token": "write",
            "attestations": "write",
            "contents": "read",
        }
        steps = job["steps"]
        names = [s.get("name") for s in steps]
        stage_idx = names.index("Verify SHA-256 Checksum Manifest and Stage Distributions")
        prov_idx = names.index("Attest Build Provenance")
        attest_sbom_idx = names.index("Attest SBOM")
        pypi_idx = names.index("Publish to PyPI")
        upload_csum_idx = names.index("Upload Checksum Artifact")
        assert stage_idx < prov_idx < attest_sbom_idx < pypi_idx < upload_csum_idx

        stage_step = steps[stage_idx]
        assert stage_step.get("id") == "stage-artifacts"
        assert "cp raw-dist/*.whl raw-dist/*.tar.gz dist/" in stage_step["run"]
        assert "raw-dist/*.cdx.json" in stage_step["run"]

        attest_sbom_step = steps[attest_sbom_idx]
        assert attest_sbom_step.get("if") == expected_gate
        assert attest_sbom_step["uses"].startswith("actions/attest@")
        assert SHA_PINNED_ACTION_RE.match(attest_sbom_step["uses"]), (
            f"{job_id}: actions/attest must be pinned to a 40-char commit SHA"
        )
        assert attest_sbom_step["with"] == {
            "subject-path": "dist/*",
            "sbom-path": "${{ steps.stage-artifacts.outputs.sbom_path }}",
        }

        upload_step = steps[upload_csum_idx]
        assert upload_step.get("if") == expected_gate
        assert upload_step["with"]["retention-days"] == "90"
        upload_paths = [
            line.strip() for line in str(upload_step["with"]["path"]).splitlines() if line.strip()
        ]
        assert upload_paths == ["checksums/SHA256SUMS", "checksums/*.cdx.json"]


@pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("jq") is None,
    reason="Bash and jq are required for release-assets SBOM verification",
)
def test_release_assets_attaches_sboms_without_clobber_and_recovers_partial_failures(
    release_workflow: dict,
    tmp_path: Path,
) -> None:
    """Verify release-assets attaches CycloneDX SBOMs idempotently, skips existing assets, and handles partial failures."""
    raw_workflow = RELEASE_WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "--clobber" not in raw_workflow

    attach_step = next(
        s
        for s in release_workflow["jobs"]["release-assets"]["steps"]
        if "gh release upload" in s.get("run", "")
    )

    asset_dir = tmp_path / "sbom_assets_run"
    pkg_meta: dict[str, tuple[str, str]] = {}
    for pkg_dir in ("core", "plugins-sinks", "plugins-workflows", "plugins-tui"):
        target = asset_dir / "packages" / pkg_dir / "pyproject.toml"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / "packages" / pkg_dir / "pyproject.toml", target)
        parsed = tomllib.loads(target.read_text(encoding="utf-8"))
        pkg_meta[pkg_dir] = (parsed["project"]["name"], parsed["project"]["version"])

    # core, plugins-sinks, and plugins-workflows published; plugins-tui failed or was already_published
    for pkg_dir in ("core", "plugins-sinks", "plugins-workflows"):
        pkg_name, pkg_ver = pkg_meta[pkg_dir]
        csum_dir = asset_dir / "checksums" / f"checksums-{pkg_dir}"
        csum_dir.mkdir(parents=True, exist_ok=True)
        (csum_dir / "SHA256SUMS").write_text(f"deadbeef  {pkg_dir}.whl\n", encoding="utf-8")
        (csum_dir / f"{pkg_name}-{pkg_ver}.cdx.json").write_text(
            '{"bomFormat":"CycloneDX","specVersion":"1.5"}\n', encoding="utf-8"
        )

    core_name, core_ver = pkg_meta["core"]
    sinks_name, sinks_ver = pkg_meta["plugins-sinks"]
    wf_name, wf_ver = pkg_meta["plugins-workflows"]
    core_tag = f"{core_name}-v{core_ver}"
    sinks_tag = f"{sinks_name}-v{sinks_ver}"
    wf_tag = f"{wf_name}-v{wf_ver}"
    core_sbom = f"{core_name}-{core_ver}.cdx.json"
    sinks_sbom = f"{sinks_name}-{sinks_ver}.cdx.json"
    wf_sbom = f"{wf_name}-{wf_ver}.cdx.json"

    bin_dir = tmp_path / "stub_gh_sbom"
    bin_dir.mkdir()
    uploads_log = tmp_path / "sbom_uploads.jsonl"
    stub_gh = bin_dir / "gh"
    stub_gh.write_text(
        f"""#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
if args[:2] == ["release", "view"]:
    tag = args[2]
    if tag == {core_tag!r}:
        print(json.dumps({{"assets": [{{"name": "SHA256SUMS"}}]}}))
        sys.exit(0)
    if tag == {sinks_tag!r}:
        print(json.dumps({{"assets": [{{"name": "SHA256SUMS"}}, {{"name": {sinks_sbom!r}}}]}}))
        sys.exit(0)
    if tag == {wf_tag!r}:
        print(json.dumps({{"assets": []}}))
        sys.exit(0)
    if tag == "v9.9.9":
        print(json.dumps({{"assets": [{{"name": {core_sbom!r}}}]}}))
        sys.exit(0)
    sys.exit(1)
if args[:2] == ["release", "upload"]:
    with open({str(uploads_log)!r}, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(args) + "\\n")
    sys.exit(0)
sys.exit(1)
""",
        encoding="utf-8",
    )
    stub_gh.chmod(0o755)

    runner_temp = tmp_path / "runner_temp_sbom"
    runner_temp.mkdir()
    res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", attach_step["run"]],
        cwd=asset_dir,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "GH_TOKEN": "ephemeral-token",
            "GITHUB_REPOSITORY": "fderuiter/imednet-toolkit",
            "GITHUB_REF": "refs/tags/v9.9.9",
            "RUNNER_TEMP": str(runner_temp),
            "PACKAGES_JSON": '["core", "plugins-sinks", "plugins-workflows", "plugins-tui"]',
        },
        capture_output=True,
        text=True,
        check=True,
    )

    assert "Skipping plugins-tui" in res.stdout
    assert f"GitHub Release {core_tag} already has SHA256SUMS; skipping upload." in res.stdout
    assert f"GitHub Release {sinks_tag} already has {sinks_sbom}; skipping upload." in res.stdout
    assert f"GitHub Release v9.9.9 already has {core_sbom}; skipping combined upload." in res.stdout

    logged_calls = [
        json.loads(line) for line in uploads_log.read_text(encoding="utf-8").splitlines()
    ]
    assert all("--clobber" not in call for call in logged_calls)
    uploaded_pairs = [(call[2], call[3].split("#", 1)[1]) for call in logged_calls]
    assert uploaded_pairs == [
        (core_tag, core_sbom),
        (wf_tag, "SHA256SUMS"),
        (wf_tag, wf_sbom),
        ("v9.9.9", "SHA256SUMS"),
        ("v9.9.9", sinks_sbom),
        ("v9.9.9", wf_sbom),
    ]


def _write_artifact_bundle(target_dir: Path, dist_stem: str) -> None:
    """Create a synthetic wheel, sdist, CycloneDX SBOM, and valid SHA256SUMS manifest."""
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / f"{dist_stem}-py3-none-any.whl").write_bytes(f"whl-{dist_stem}".encode())
    (target_dir / f"{dist_stem}.tar.gz").write_bytes(f"sdist-{dist_stem}".encode())
    (target_dir / f"{dist_stem}.cdx.json").write_text(
        '{"bomFormat":"CycloneDX","specVersion":"1.5"}\n',
        encoding="utf-8",
    )
    subprocess.run(
        [
            "bash",
            "-euo",
            "pipefail",
            "-c",
            "sha256sum ./*.whl ./*.tar.gz ./*.cdx.json | sed 's| \\./| |' > SHA256SUMS",
        ],
        cwd=target_dir,
        check=True,
    )


@pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("jq") is None or shutil.which("sha256sum") is None,
    reason="Bash, jq, and sha256sum are required for wheel staging script verification",
)
@pytest.mark.parametrize(
    "job_id",
    ["verify-test-core", "verify-test-plugins", "verify-contracts"],
)
def test_wheel_verification_staging_supports_nested_and_flat_layouts(
    release_workflow: dict,
    tmp_path: Path,
    job_id: str,
) -> None:
    """Verify wheel verification jobs handle nested multi-package and flat single-package layouts."""
    stage_step = next(
        s
        for s in release_workflow["jobs"][job_id]["steps"]
        if s.get("name") == "Verify Artifact Checksums and Stage Wheels"
    )
    assert stage_step.get("env", {}).get("PACKAGES_JSON") == "${{ needs.plan.outputs.packages }}"
    script = stage_step["run"]

    # Nested multi-package layout
    nested_dir = tmp_path / f"{job_id}_nested"
    _write_artifact_bundle(nested_dir / "release-artifacts" / "dist-core", "imednet-1.0.0")
    _write_artifact_bundle(
        nested_dir / "release-artifacts" / "dist-plugins-workflows",
        "imednet_workflows-0.4.0",
    )
    subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=nested_dir,
        env={**os.environ, "PACKAGES_JSON": '["core", "plugins-workflows"]'},
        check=True,
    )
    assert {p.name for p in (nested_dir / "dist").iterdir()} == {
        "imednet-1.0.0-py3-none-any.whl",
        "imednet_workflows-0.4.0-py3-none-any.whl",
    }

    # Flat single-package layout (actions/download-artifact v8 single-match behavior)
    flat_dir = tmp_path / f"{job_id}_flat"
    _write_artifact_bundle(flat_dir / "release-artifacts", "imednet_workflows-0.4.0")
    subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=flat_dir,
        env={**os.environ, "PACKAGES_JSON": '["plugins-workflows"]'},
        check=True,
    )
    assert {p.name for p in (flat_dir / "dist").iterdir()} == {
        "imednet_workflows-0.4.0-py3-none-any.whl",
    }

    # Negative: tampered wheel in flat layout fails checksum verification
    (flat_dir / "release-artifacts" / "imednet_workflows-0.4.0-py3-none-any.whl").write_bytes(
        b"tampered"
    )
    tampered = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=flat_dir,
        env={**os.environ, "PACKAGES_JSON": '["plugins-workflows"]'},
        capture_output=True,
        text=True,
        check=False,
    )
    assert tampered.returncode != 0

    # Negative: single-package flat layout without SHA256SUMS fails closed
    missing_dir = tmp_path / f"{job_id}_missing_sums"
    (missing_dir / "release-artifacts").mkdir(parents=True)
    (missing_dir / "release-artifacts" / "imednet_workflows-0.4.0-py3-none-any.whl").write_bytes(
        b"whl"
    )
    missing = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=missing_dir,
        env={**os.environ, "PACKAGES_JSON": '["plugins-workflows"]'},
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing.returncode != 0
    assert "Missing artifact directory for planned package 'plugins-workflows'" in missing.stderr

    # Negative: multi-package run with missing planned package fails closed even if flat SHA256SUMS exists
    partial_dir = tmp_path / f"{job_id}_partial_multi"
    _write_artifact_bundle(partial_dir / "release-artifacts", "imednet_workflows-0.4.0")
    partial_res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=partial_dir,
        env={**os.environ, "PACKAGES_JSON": '["core", "plugins-workflows"]'},
        capture_output=True,
        text=True,
        check=False,
    )
    assert partial_res.returncode != 0
    assert "Missing artifact directory for planned package 'core'" in partial_res.stderr


@pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("jq") is None or shutil.which("sha256sum") is None,
    reason="Bash, jq, and sha256sum are required for verify-consumption staging verification",
)
def test_verify_consumption_staging_supports_nested_and_single_flat_layouts(
    release_workflow: dict,
    tmp_path: Path,
) -> None:
    """Verify verify-consumption stages nested multi-package and flat single-package layouts while failing closed."""
    stage_step = next(
        s
        for s in release_workflow["jobs"]["verify-consumption"]["steps"]
        if s.get("name") == "Verify Artifact Checksums and Stage Distributions"
    )
    script = stage_step["run"]

    # Nested multi-package layout
    nested_dir = tmp_path / "consumption_nested"
    _write_artifact_bundle(nested_dir / "release-artifacts" / "dist-core", "imednet-1.0.0")
    _write_artifact_bundle(
        nested_dir / "release-artifacts" / "dist-plugins-workflows",
        "imednet_workflows-0.4.0",
    )
    subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=nested_dir,
        env={**os.environ, "PACKAGES_JSON": '["core", "plugins-workflows"]'},
        check=True,
    )
    assert {p.name for p in (nested_dir / "dist").iterdir()} == {
        "imednet-1.0.0-py3-none-any.whl",
        "imednet-1.0.0.tar.gz",
        "imednet_workflows-0.4.0-py3-none-any.whl",
        "imednet_workflows-0.4.0.tar.gz",
    }

    # Flat single-package layout
    flat_dir = tmp_path / "consumption_flat"
    _write_artifact_bundle(flat_dir / "release-artifacts", "imednet_workflows-0.4.0")
    subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=flat_dir,
        env={**os.environ, "PACKAGES_JSON": '["plugins-workflows"]'},
        check=True,
    )
    assert {p.name for p in (flat_dir / "dist").iterdir()} == {
        "imednet_workflows-0.4.0-py3-none-any.whl",
        "imednet_workflows-0.4.0.tar.gz",
    }

    # Negative: single-package flat layout without SHA256SUMS fails closed
    missing_sums_dir = tmp_path / "consumption_missing_sums"
    (missing_sums_dir / "release-artifacts").mkdir(parents=True)
    (
        missing_sums_dir / "release-artifacts" / "imednet_workflows-0.4.0-py3-none-any.whl"
    ).write_bytes(b"whl")
    missing_sums = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=missing_sums_dir,
        env={**os.environ, "PACKAGES_JSON": '["plugins-workflows"]'},
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing_sums.returncode != 0
    assert (
        "Missing artifact directory for planned package 'plugins-workflows'" in missing_sums.stderr
    )

    # Negative: multi-package run with missing planned package fails closed even if flat SHA256SUMS exists
    partial_dir = tmp_path / "consumption_partial_multi"
    _write_artifact_bundle(partial_dir / "release-artifacts", "imednet_workflows-0.4.0")
    partial_res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=partial_dir,
        env={**os.environ, "PACKAGES_JSON": '["core", "plugins-workflows"]'},
        capture_output=True,
        text=True,
        check=False,
    )
    assert partial_res.returncode != 0
    assert "Missing artifact directory for planned package 'core'" in partial_res.stderr


@pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("jq") is None,
    reason="Bash and jq are required for release-assets flat layout verification",
)
def test_release_assets_supports_flat_single_and_partial_publish_checksums(
    release_workflow: dict,
    tmp_path: Path,
) -> None:
    """Verify release-assets resolves flat checksum directories for single-package and partial-publish runs."""
    attach_step = next(
        s
        for s in release_workflow["jobs"]["release-assets"]["steps"]
        if "gh release upload" in s.get("run", "")
    )
    script = attach_step["run"]

    pkg_meta: dict[str, tuple[str, str]] = {}
    for pkg_dir in ("core", "plugins-workflows"):
        parsed = tomllib.loads(
            (ROOT / "packages" / pkg_dir / "pyproject.toml").read_text(encoding="utf-8")
        )
        pkg_meta[pkg_dir] = (parsed["project"]["name"], parsed["project"]["version"])

    core_name, core_ver = pkg_meta["core"]
    wf_name, wf_ver = pkg_meta["plugins-workflows"]
    core_tag = f"{core_name}-v{core_ver}"
    wf_tag = f"{wf_name}-v{wf_ver}"
    wf_sbom = f"{wf_name}-{wf_ver}.cdx.json"

    def _run_release_assets(
        case_name: str,
        packages_json: str,
        *,
        include_sbom: bool,
    ) -> tuple[subprocess.CompletedProcess[str], list[tuple[str, str]]]:
        work_dir = tmp_path / case_name
        for pkg_dir in ("core", "plugins-workflows"):
            target = work_dir / "packages" / pkg_dir / "pyproject.toml"
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / "packages" / pkg_dir / "pyproject.toml", target)

        csum_dir = work_dir / "checksums"
        csum_dir.mkdir(parents=True, exist_ok=True)
        (csum_dir / "SHA256SUMS").write_text("deadbeef  imednet_workflows.whl\n", encoding="utf-8")
        if include_sbom:
            (csum_dir / wf_sbom).write_text(
                '{"bomFormat":"CycloneDX","specVersion":"1.5"}\n',
                encoding="utf-8",
            )

        bin_dir = work_dir / "stub_bin"
        bin_dir.mkdir()
        uploads_log = work_dir / "uploads.jsonl"
        stub_gh = bin_dir / "gh"
        stub_gh.write_text(
            f"""#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
if args[:2] == ["release", "view"]:
    tag = args[2]
    if tag in {{{core_tag!r}, {wf_tag!r}, "v9.9.9"}}:
        print(json.dumps({{"assets": []}}))
        sys.exit(0)
    sys.exit(1)
if args[:2] == ["release", "upload"]:
    with open({str(uploads_log)!r}, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(args) + "\\n")
    sys.exit(0)
sys.exit(1)
""",
            encoding="utf-8",
        )
        stub_gh.chmod(0o755)

        runner_temp = work_dir / "runner_temp"
        runner_temp.mkdir()
        res = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", script],
            cwd=work_dir,
            env={
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "GH_TOKEN": "ephemeral-token",
                "GITHUB_REPOSITORY": "fderuiter/imednet-toolkit",
                "GITHUB_REF": "refs/tags/v9.9.9",
                "RUNNER_TEMP": str(runner_temp),
                "PACKAGES_JSON": packages_json,
            },
            capture_output=True,
            text=True,
            check=True,
        )
        if not uploads_log.exists():
            return res, []
        logged_calls = [
            json.loads(line) for line in uploads_log.read_text(encoding="utf-8").splitlines()
        ]
        uploaded_pairs = [(call[2], call[3].split("#", 1)[1]) for call in logged_calls]
        return res, uploaded_pairs

    # 1. Single-package flat layout attaches SHA256SUMS and SBOM to per-package and combined releases
    _, single_uploads = _run_release_assets(
        "flat_single",
        '["plugins-workflows"]',
        include_sbom=True,
    )
    assert single_uploads == [
        (wf_tag, "SHA256SUMS"),
        (wf_tag, wf_sbom),
        ("v9.9.9", "SHA256SUMS"),
        ("v9.9.9", wf_sbom),
    ]

    # 2. Multi-package partial-publish with single surviving flat artifact attaches ONLY to matching package
    partial_res, partial_uploads = _run_release_assets(
        "flat_partial_matched",
        '["core", "plugins-workflows"]',
        include_sbom=True,
    )
    assert "Skipping core" in partial_res.stdout
    assert partial_uploads == [
        (wf_tag, "SHA256SUMS"),
        (wf_tag, wf_sbom),
        ("v9.9.9", "SHA256SUMS"),
        ("v9.9.9", wf_sbom),
    ]

    # 3. Negative: multi-package partial-publish with flat SHA256SUMS but no matching SBOM attaches nothing
    unmatched_res, unmatched_uploads = _run_release_assets(
        "flat_partial_unmatched",
        '["core", "plugins-workflows"]',
        include_sbom=False,
    )
    assert "Skipping core" in unmatched_res.stdout
    assert "Skipping plugins-workflows" in unmatched_res.stdout
    assert unmatched_uploads == []
