"""Guard shared verification tasks and public package metadata against drift."""

import copy
import os
import re
import shlex
import shutil
import subprocess
import tomllib
from pathlib import Path, PurePosixPath

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SETUP_WORKSPACE_USES = "./.github/actions/setup-workspace"
SETUP_WORKSPACE_ACTION_PATH = ROOT / ".github/actions/setup-workspace/action.yml"
SHA_SETUP_UV_RE = re.compile(r"^astral-sh/setup-uv@[0-9a-f]{40}$")
EXPECTED_SETUP_WORKSPACE_JOBS: dict[str, tuple[str, ...]] = {
    "ci.yml": (
        "fast-checks",
        "quality",
        "test-core",
        "core-coverage",
        "test-plugins",
        "workspace-contracts",
        "test-core-supported-python",
        "test-supported-python",
        "build",
        "validate-package-consumption",
        "integration-sandbox",
        "docs",
    ),
    "main-assurance.yml": (
        "fast-checks",
        "quality",
        "build",
        "test-core",
        "core-coverage",
        "test-plugins",
        "workspace-contracts",
        "validate-package-consumption",
        "integration-sandbox",
        "deep-fuzzing",
        "docs",
        "capture-assets",
    ),
    "release.yml": (
        "build",
        "verify-quality",
        "verify-test-core",
        "verify-core-coverage",
        "verify-test-plugins",
        "verify-contracts",
        "verify-consumption",
    ),
    "copilot-setup-steps.yml": ("copilot-setup-steps",),
    "dependency-audit.yml": ("audit-dependencies",),
    "live-tests.yml": ("live-validation",),
}
EXPECTED_RUFF_SELECT = {
    "PL",
    "PIE",
    "FURB",
    "E",
    "F",
    "I",
    "N",
    "SLF",
    "D",
    "S",
    "B",
    "C4",
    "C901",
    "SIM",
    "UP",
    "PT",
    "RET",
    "RUF",
}
EXPECTED_TEST_IGNORES = [
    "SLF001",
    "S",
    "D",
    "PT",
    "SIM",
    "RUF",
    "B",
    "RET",
    "UP",
    "C",
    "E501",
    "PLR0911",
    "PLR0912",
    "PLR0913",
    "PLR0915",
    "PLR0917",
]
EXPECTED_WORKFLOW_JOB_TIMEOUTS: dict[str, dict[str, int]] = {
    "ci.yml": {
        "dependency-review": 10,
        "plan": 5,
        "fast-checks": 15,
        "quality": 15,
        "test-core": 25,
        "core-coverage": 5,
        "test-plugins": 20,
        "workspace-contracts": 15,
        "build": 10,
        "test-core-supported-python": 30,
        "test-supported-python": 25,
        "validate-package-consumption": 15,
        "integration-sandbox": 15,
        "docs": 25,
        "ci-gate": 5,
    },
    "main-assurance.yml": {
        "plan": 5,
        "fast-checks": 15,
        "quality": 15,
        "build": 10,
        "test-core": 25,
        "core-coverage": 5,
        "test-plugins": 25,
        "workspace-contracts": 15,
        "validate-package-consumption": 15,
        "integration-sandbox": 15,
        "scorecard": 15,
        "deep-fuzzing": 45,
        "docs": 25,
        "assurance-gate": 5,
        "deploy-docs": 10,
        "capture-assets": 20,
    },
    "live-tests.yml": {
        "live-validation": 30,
    },
    "copilot-setup-steps.yml": {
        "copilot-setup-steps": 15,
    },
    "release-please.yml": {
        "release-please": 10,
        "release": 5,
    },
    "release.yml": {
        "plan": 5,
        "build": 15,
        "verify-quality": 20,
        "verify-test-core": 30,
        "verify-core-coverage": 10,
        "verify-test-plugins": 25,
        "verify-contracts": 15,
        "verify-consumption": 20,
        "verify": 5,
        "publish-companions": 15,
        "publish-core": 15,
        "release-assets": 10,
        "verify-pypi-parity": 10,
    },
    "pypi-parity.yml": {
        "verify-pypi-parity": 10,
    },
    "pre-commit-autoupdate.yml": {
        "autoupdate": 10,
    },
    "codeql.yml": {
        "analyze": 30,
    },
    "semantic-pr-title.yml": {
        "semantic-pr-title": 5,
    },
    "cancel-closed-pr-ci.yml": {
        "cancel-ci": 5,
    },
    "branch-protection-drift.yml": {
        "verify-branch-protection": 5,
    },
    "dependency-audit.yml": {
        "audit-dependencies": 10,
    },
}


def _assert_job_timeout_minutes(
    ctx: str,
    job: dict,
    *,
    min_minutes: int = 1,
    max_minutes: int = 60,
) -> int:
    timeout = job.get("timeout-minutes")
    assert isinstance(timeout, int) and not isinstance(timeout, bool), (
        f"{ctx} missing integer timeout-minutes: {timeout!r}"
    )
    assert min_minutes <= timeout <= max_minutes, (
        f"{ctx} timeout-minutes={timeout} outside [{min_minutes}, {max_minutes}]"
    )
    return timeout


def _workflow_triggers(pipeline: dict) -> dict:
    return pipeline.get("on") or pipeline.get(True) or {}


def _load_guardrail_manifests() -> tuple[dict, dict, dict, dict]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    hooks = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    typos_cfg = tomllib.loads((ROOT / "typos.toml").read_text(encoding="utf-8"))
    pipeline = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    return project, hooks, typos_cfg, pipeline


def _assert_guardrail_contract(
    project: dict,
    hooks: dict,
    typos_cfg: dict,
    pipeline: dict,
) -> None:
    dep_groups = project["dependency-groups"]
    dev_deps = dep_groups["dev"]
    assert project.get("tool", {}).get("uv", {}).get("default-groups") == ["dev"]

    quality_pins = project["tool"]["imednet"]["quality-pins"]
    uv_pin = quality_pins.get("uv")
    assert isinstance(uv_pin, str) and re.fullmatch(r"\d+\.\d+(?:\.\d+)?", uv_pin), (
        f"Invalid quality pin for uv: {uv_pin!r}"
    )
    migrated_tools = {"pre-commit", "pip-audit", "semgrep", "vulture", "pylint", "zizmor"}
    assert migrated_tools.isdisjoint(set(quality_pins)), (
        f"Migrated tools must not remain in [tool.imednet.quality-pins]: "
        f"{sorted(migrated_tools & set(quality_pins))}"
    )

    expected_tool_groups = {
        "pre-commit": "pre-commit",
        "audit": "pip-audit",
        "vulture": "vulture",
        "pylint": "pylint",
        "zizmor": "zizmor",
        "release": "twine",
        "playwright": "playwright",
    }
    for group_name, pkg_name in expected_tool_groups.items():
        group_deps = dep_groups.get(group_name)
        assert isinstance(group_deps, list) and group_deps, (
            f"Missing non-default [dependency-groups].{group_name}"
        )
        pinned = next((d for d in group_deps if d.startswith(f"{pkg_name}==")), None)
        assert pinned is not None, (
            f"Missing exact {pkg_name}== pin in [dependency-groups].{group_name}"
        )
        assert re.fullmatch(r"\d+\.\d+(?:\.\d+)?", pinned.split("==", 1)[1]), (
            f"Invalid {pkg_name} pin in [dependency-groups].{group_name}: {pinned!r}"
        )
        assert not any(d == pkg_name or d.startswith(f"{pkg_name}==") for d in dev_deps), (
            f"Tool {pkg_name!r} must stay out of [dependency-groups].dev"
        )

    from scripts import audit_dependencies

    default_audit_cmd = audit_dependencies.build_pip_audit_command(
        repo_root=ROOT,
        target_dir=ROOT,
    )
    assert default_audit_cmd[:7] == [
        "uv",
        "run",
        "--locked",
        "--inexact",
        "--only-group",
        "audit",
        "pip-audit",
    ]

    semgrep_in_path = ROOT / ".github/requirements/semgrep-requirements.in"
    assert semgrep_in_path.is_file(), "Missing .github/requirements/semgrep-requirements.in"
    semgrep_reqs_path = ROOT / ".github/requirements/semgrep-requirements.txt"
    assert semgrep_reqs_path.is_file(), "Missing .github/requirements/semgrep-requirements.txt"
    semgrep_rules_path = ROOT / ".github/semgrep/security-audit.yml"
    assert semgrep_rules_path.is_file(), "Missing vendored .github/semgrep/security-audit.yml"

    default_env = project["tool"]["hatch"]["envs"]["default"]
    assert default_env.get("detached") is True
    assert "dependencies" not in default_env
    assert "dependency-groups" not in default_env

    lint_env = project["tool"]["hatch"]["envs"]["lint"]
    assert lint_env.get("detached") is True
    assert "python" not in lint_env
    assert "dependencies" not in lint_env
    assert "dependency-groups" not in lint_env
    lint_env_vars = lint_env.get("env-vars", {})
    assert "UV_NO_CONFIG" not in lint_env_vars
    assert "PYTHONPATH" not in lint_env_vars
    assert lint_env_vars.get("MYPY_CACHE_DIR") == ".mypy_cache/lint"

    ruff_pin = next((d for d in dev_deps if d.startswith("ruff==")), None)
    assert ruff_pin is not None
    assert re.fullmatch(r"\d+\.\d+(?:\.\d+)?", ruff_pin.split("==", 1)[1])

    typos_pin = next((d for d in dev_deps if d.startswith("typos==")), None)
    assert typos_pin is not None
    assert re.fullmatch(r"\d+\.\d+(?:\.\d+)?", typos_pin.split("==", 1)[1])
    assert "typos" not in dev_deps

    dup_env = project["tool"]["hatch"]["envs"]["duplication"]
    assert dup_env.get("detached") is True
    assert "dependencies" not in dup_env

    extend_words = typos_cfg.get("default", {}).get("extend-words", {})
    assert extend_words.get("VAS") == "VAS"
    assert extend_words.get("SOID") == "SOID"

    sha_re = re.compile(r"^[0-9a-f]{40}$")
    for repo in hooks["repos"]:
        if repo.get("repo") != "local":
            assert sha_re.fullmatch(str(repo.get("rev", ""))), (
                f"External pre-commit repo {repo.get('repo')} must be SHA-pinned, "
                f"got {repo.get('rev')!r}"
            )
            assert "ruff-pre-commit" not in str(repo.get("repo", "")), (
                "ruff-pre-commit must be a local uv run --locked hook"
            )
            assert "crate-ci/typos" not in str(repo.get("repo", "")), (
                "crate-ci/typos must be a local uv run --locked hook"
            )

    secrets_repo = next(repo for repo in hooks["repos"] if "Yelp/detect-secrets" in repo["repo"])
    assert [h["id"] for h in secrets_repo["hooks"]] == ["detect-secrets"]
    assert secrets_repo["hooks"][0].get("args") == ["--baseline", ".secrets.baseline"]

    local_repo = next(repo for repo in hooks["repos"] if repo["repo"] == "local")
    local_hooks_by_id = {h["id"]: h for h in local_repo["hooks"]}
    assert {
        "ruff-check",
        "ruff-format",
        "typos",
        "check-root-sanitization",
        "check-model-stubs",
        "zizmor",
        "mypy-scripts",
    } <= set(local_hooks_by_id)

    ruff_check_hook = local_hooks_by_id["ruff-check"]
    assert (
        ruff_check_hook["entry"]
        == "uv run --locked --inexact --only-group dev ruff check --force-exclude"
    )
    assert ruff_check_hook.get("args") == ["--fix", "--exit-non-zero-on-fix"]
    assert not any("UP038" in str(arg) for arg in ruff_check_hook.get("args", []))

    ruff_format_hook = local_hooks_by_id["ruff-format"]
    assert (
        ruff_format_hook["entry"]
        == "uv run --locked --inexact --only-group dev ruff format --force-exclude"
    )

    typos_hook = local_hooks_by_id["typos"]
    assert typos_hook["entry"] == "uv run --locked --inexact --only-group dev typos"
    typos_hook_args = typos_hook.get("args")
    assert typos_hook_args == ["--force-exclude"]
    assert "--write-changes" not in typos_hook_args
    assert "--diff" not in typos_hook_args

    root_hook = local_hooks_by_id["check-root-sanitization"]
    assert (
        root_hook["entry"]
        == "uv run --locked --inexact --no-default-groups --package imednet python scripts/check_root_files.py"
    )
    assert root_hook.get("pass_filenames") is False
    assert root_hook.get("always_run") is True
    model_stubs_hook = local_hooks_by_id["check-model-stubs"]
    assert "python -m imednet.models.engine --check" in model_stubs_hook["entry"]
    assert model_stubs_hook.get("pass_filenames") is False
    assert model_stubs_hook.get("always_run") is not True
    hook_files_re = re.compile(str(model_stubs_hook["files"]))
    assert hook_files_re.search("packages/core/src/imednet/models/study_config.py")
    assert hook_files_re.search("packages/core/src/imednet/models/studies.pyi")
    assert hook_files_re.search("imednet.postman_collection.json")
    assert hook_files_re.search(
        "packages/core/src/imednet/resources/imednet.postman_collection.json"
    )
    assert not hook_files_re.search("packages/core/src/imednet/sdk.py")
    assert not hook_files_re.search("README.md")

    zizmor_hook = local_hooks_by_id["zizmor"]
    assert (
        zizmor_hook["entry"]
        == "uv run --locked --inexact --only-group zizmor zizmor --persona=auditor --offline --no-progress --collect workflows actions -- ."
    )
    assert zizmor_hook.get("pass_filenames") is False
    assert zizmor_hook.get("always_run") is not True
    zizmor_files_re = re.compile(str(zizmor_hook["files"]))
    assert zizmor_files_re.search(".github/workflows/ci.yml")
    assert zizmor_files_re.search(".github/actions/setup-workspace/action.yml")
    assert zizmor_files_re.search(".github/zizmor.yml")
    assert not zizmor_files_re.search(".github/dependabot.yml")
    assert not zizmor_files_re.search("packages/core/src/imednet/sdk.py")
    assert not zizmor_files_re.search("README.md")
    assert (ROOT / ".github/zizmor.yml").is_file()
    assert not (ROOT / "zizmor.yml").exists()

    mypy_scripts_hook = local_hooks_by_id["mypy-scripts"]
    assert "mypy scripts" in mypy_scripts_hook["entry"]
    assert mypy_scripts_hook.get("pass_filenames") is False
    assert mypy_scripts_hook.get("always_run") is not True
    mypy_scripts_files_re = re.compile(str(mypy_scripts_hook["files"]))
    assert mypy_scripts_files_re.search("scripts/run_quality_gates.py")
    assert mypy_scripts_files_re.search("scripts/wizards/setup_wizard.py")
    assert not mypy_scripts_files_re.search("packages/core/src/imednet/sdk.py")
    assert not mypy_scripts_files_re.search("README.md")

    ruff_lint = project["tool"]["ruff"]["lint"]
    assert set(ruff_lint["select"]) == EXPECTED_RUFF_SELECT
    global_ignores = set(ruff_lint.get("ignore", []))
    assert global_ignores.isdisjoint({"S101", "S106", "PLE0704", "F811"}), (
        f"Masked bug/security Ruff rules must not be globally ignored: "
        f"{sorted(global_ignores & {'S101', 'S106', 'PLE0704', 'F811'})}"
    )
    forbidden_complexity_and_dead = {
        "C901",
        "PLR0911",
        "PLR0912",
        "PLR0913",
        "PLR0915",
        "PLR0917",
        "E501",
        "E701",
        "E713",
        "F405",
        "ANN",
    }
    assert global_ignores.isdisjoint(forbidden_complexity_and_dead), (
        f"Complexity, line-length, and dead Ruff rules must not be globally ignored: "
        f"{sorted(global_ignores & forbidden_complexity_and_dead)}"
    )
    per_file_ignores = ruff_lint["per-file-ignores"]
    pytest_options = project["tool"]["pytest"]["ini_options"]
    testpaths = pytest_options["testpaths"]
    assert set(testpaths) >= {
        "tests",
        "packages/plugins-sinks/tests",
        "packages/plugins-tui/tests",
        "packages/providers-airflow/tests",
    }
    assert pytest_options.get("pythonpath") == ["."]
    assert pytest_options.get("strict_markers") is True
    assert pytest_options.get("strict_config") is True
    assert pytest_options.get("asyncio_default_fixture_loop_scope") == "function"
    banned_warning_ignores = {
        "ignore::ResourceWarning",
        "ignore:Exception ignored in",
        "ignore::pytest.PytestUnraisableExceptionWarning",
        "ignore::pytest.PytestUnknownMarkWarning",
        "ignore::pytest.PytestDeprecationWarning",
    }
    configured_filters = set(pytest_options.get("filterwarnings", []))
    assert configured_filters.isdisjoint(banned_warning_ignores), (
        f"Blanket pytest warning ignores must not be configured: "
        f"{sorted(configured_filters & banned_warning_ignores)}"
    )
    for testpath in testpaths:
        assert per_file_ignores.get(f"{testpath}/**/*.py") == EXPECTED_TEST_IGNORES
    assert per_file_ignores.get("packages/providers-airflow/tests/**/*.py") == EXPECTED_TEST_IGNORES
    for path_glob, ignored_rules in per_file_ignores.items():
        if path_glob.startswith("tests/") or "/tests/" in path_glob:
            assert "F821" not in ignored_rules, f"F821 must not be ignored for {path_glob}"
        if path_glob.startswith("packages/") and "/src/" in path_glob:
            assert "S307" not in ignored_rules, f"S307 must not be ignored for {path_glob}"
            assert "S608" not in ignored_rules, (
                f"File-wide S608 must not be ignored for {path_glob}"
            )
        if path_glob.startswith("packages/") and "/tests/" not in path_glob and "*" in path_glob:
            assert "SLF001" not in ignored_rules, (
                f"Package-wide SLF001 glob must not be configured: {path_glob}"
            )
            ratcheted_overlap = set(ignored_rules) & {
                "C901",
                "E501",
                "PLR0911",
                "PLR0912",
                "PLR0913",
                "PLR0915",
                "PLR0917",
            }
            assert not ratcheted_overlap, (
                f"Package-wide complexity/line-length glob must not be configured: "
                f"{path_glob} ({sorted(ratcheted_overlap)})"
            )
        if path_glob.startswith("scripts/"):
            assert "S" not in ignored_rules, (
                f"Blanket Bandit 'S' ignore must not be configured for {path_glob}"
            )

    locked_uv_prefix = "uv run --locked --all-packages --all-extras "
    locked_uv_docs_prefix = "uv run --locked --all-packages --all-extras --group docs "
    expected_quality_runner = (
        f"{locked_uv_prefix}python scripts/run_quality_gates.py --with-pre-commit"
    )
    expected_package_tests_runner = (
        f"{locked_uv_docs_prefix}python scripts/run_package_tests.py --all"
    )

    default_scripts = default_env["scripts"]
    assert default_scripts["verify-static"] == expected_quality_runner
    assert default_scripts["verify-tests"] == expected_package_tests_runner
    assert default_scripts["verify"] == ["verify-static", "verify-tests"]
    assert default_scripts["test"] == f"{locked_uv_docs_prefix}pytest --ignore=tests/live/ {{args}}"
    for docs_script in (
        "docs",
        "build-docs",
        "typecheck-docs",
        "validate-docs",
        "typecheck_docs",
        "validate_docs",
    ):
        assert "--locked" in default_scripts[docs_script]
        assert "--group docs" in default_scripts[docs_script]
    expected_pyodide_runner = (
        "uv run --locked --inexact --only-group playwright "
        "python scripts/verify_pyodide_tutorials.py {args}"
    )
    for pyodide_script in ("verify-pyodide-tutorials", "verify_pyodide_tutorials"):
        assert default_scripts[pyodide_script] == expected_pyodide_runner

    lint_scripts = lint_env["scripts"]
    assert lint_scripts["all"] == expected_quality_runner
    assert lint_scripts["fmt"] == f"{locked_uv_prefix}ruff format --check {{args:.}}"
    assert lint_scripts["ruff-check"] == f"{locked_uv_prefix}ruff check {{args:.}}"
    assert (
        lint_scripts["model-stubs"] == f"{locked_uv_prefix}python -m imednet.models.engine --check"
    )
    assert (
        lint_scripts["model-typecheck"]
        == f"{locked_uv_prefix}python -m imednet.models.engine --typecheck"
    )
    assert lint_scripts["typos-check"] == f"{locked_uv_prefix}typos --force-exclude {{args:.}}"
    assert "--diff" not in lint_scripts["typos-check"]
    assert (
        lint_scripts["secrets"]
        == "uv run --locked --inexact --only-group pre-commit pre-commit run detect-secrets --all-files"  # pragma: allowlist secret
    )
    assert "detect-secrets-hook" not in lint_scripts["secrets"]
    assert "run_secret_scan.py" not in lint_scripts["secrets"]
    assert lint_scripts["audit"] == f"{locked_uv_prefix}python scripts/audit_dependencies.py"
    assert "--ignore-vuln" not in lint_scripts["audit"]
    assert (
        lint_scripts["semgrep-check"]
        == f"{locked_uv_prefix}python scripts/run_semgrep.py --config .github/semgrep/security-audit.yml {{args:packages scripts}}"
    )
    assert "--config p/" not in lint_scripts["semgrep-check"]
    assert re.search(r"(?<![A-Za-z0-9_.-])p/security-audit", lint_scripts["semgrep-check"]) is None
    assert (
        lint_scripts["vulture-check"]
        == "uv run --locked --inexact --only-group vulture vulture {args:packages} vulture_whitelist.py --min-confidence 80 --exclude **/tests/**,**/docs/**,**/scripts/**"
    )
    assert (
        lint_scripts["mypy-check"]
        == f"{locked_uv_prefix}mypy {{args:packages examples tests/typing/endpoint_contracts.py scripts}}"
    )
    mypy_cfg = project["tool"]["mypy"]
    assert "mypy_path" not in mypy_cfg
    assert mypy_cfg.get("python_version") == "3.12"
    assert mypy_cfg.get("strict") is True
    assert mypy_cfg.get("warn_unused_ignores") is not False
    assert mypy_cfg.get("warn_redundant_casts") is not False
    assert "scripts" in mypy_cfg.get("files", [])
    assert any(d.startswith("types-PyYAML") for d in dev_deps)
    assert not any(d.lower().startswith("playwright") for d in dev_deps)
    ignored_import_modules = {
        mod
        for override in mypy_cfg.get("overrides", [])
        if override.get("ignore_missing_imports") is True
        for mod in override.get("module", [])
    }
    assert {"playwright", "playwright.*"} <= ignored_import_modules
    assert "{args:packages scripts}" in lint_scripts["semgrep-check"]
    for pkg_scoped_task in ("vulture-check", "pylint-sim", "symilar-check"):
        assert "{args:packages}" in lint_scripts[pkg_scoped_task]

    expected_pylint_cmd = (
        "uv run --locked --inexact --only-group pylint "
        "pylint --rcfile=pyproject.toml --disable=all --enable=duplicate-code {args:packages}"
    )
    assert lint_scripts["symilar-check"] == expected_pylint_cmd
    assert "--fail-under" not in lint_scripts["symilar-check"]
    assert "--enable=similarities" not in lint_scripts["symilar-check"]
    assert lint_scripts["pylint-sim"] == expected_pylint_cmd

    dup_scripts = project["tool"]["hatch"]["envs"]["duplication"]["scripts"]
    assert dup_scripts["check"] == expected_pylint_cmd

    quality_scripts = project["tool"]["hatch"]["envs"]["quality"]["scripts"]
    assert quality_scripts["all"] == [
        "hatch run lint:all",
    ]

    triggers = _workflow_triggers(pipeline)
    assert "pull_request" in triggers
    assert set(triggers["pull_request"].get("types", [])) == {
        "opened",
        "synchronize",
        "reopened",
    }
    assert "edited" not in triggers["pull_request"].get("types", [])
    assert "merge_group" in triggers
    assert "workflow_dispatch" in triggers

    jobs = pipeline["jobs"]
    assert "global-lint" not in jobs
    assert "semantic-pr-title" not in jobs
    assert "ci-gate" in jobs
    assert jobs["fast-checks"]["name"] == "Fast Checks"
    assert jobs["quality"]["name"] == "Workspace Quality & Security"
    assert jobs["ci-gate"]["name"] == "CI Gate"
    assert jobs["core-coverage"]["name"] == "Core Coverage Gate"

    for job_key in ("fast-checks", "quality"):
        job_steps = jobs[job_key]["steps"]
        assert any(s.get("uses") == SETUP_WORKSPACE_USES for s in job_steps)
        job_runs = [s.get("run", "") for s in job_steps if "run" in s]
        assert not any("pip install" in r for r in job_runs)

    fast_checks_runs = "\n".join(
        s.get("run", "") for s in jobs["fast-checks"]["steps"] if "run" in s
    )
    assert (
        "uv run --locked --inexact --only-group pre-commit "
        "pre-commit run --all-files --show-diff-on-failure"
    ) in fast_checks_runs
    assert "python scripts/run_fast_hygiene_checks.py" in fast_checks_runs
    from scripts import run_fast_hygiene_checks

    hygiene_cmds = dict(run_fast_hygiene_checks.build_script_commands())
    assert hygiene_cmds["lint-readme"][-1] == "scripts/lint_readme.py"
    assert hygiene_cmds["check-root-files"][-1] == "scripts/check_root_files.py"
    assert hygiene_cmds["validate-release-notes"][-1] == "scripts/validate_release_notes.py"
    assert run_fast_hygiene_checks.VALIDATE_DOCS_CHECKS == (
        "check_documented_extras",
        "check_packages_registered",
        "check_readme_github_pages_routes",
        "check_pypi_installs",
        "check_cli_snippets",
    )
    assert "tests/core/test_fuzz.py" in fast_checks_runs
    assert "tests/core/test_performance.py" in fast_checks_runs

    def _job_needs(job_key: str) -> list[str]:
        raw = jobs[job_key].get("needs", [])
        return [raw] if isinstance(raw, str) else list(raw)

    for parallel_job in (
        "fast-checks",
        "quality",
        "test-core",
        "test-plugins",
        "build",
        "docs",
        "integration-sandbox",
    ):
        assert _job_needs(parallel_job) == ["plan"], f"{parallel_job} must depend only on plan"

    assert jobs["quality"].get("if") == "needs.plan.outputs.run_quality == 'true'"
    assert jobs["test-core"].get("if") == "needs.plan.outputs.core_impacted == 'true'"
    assert jobs["test-core"]["strategy"]["matrix"]["shard"] == [1, 2, 3, 4]
    assert set(_job_needs("core-coverage")) == {"plan", "test-core"}
    assert jobs["test-plugins"].get("if") == "needs.plan.outputs.plugin_matrix != '[]'"

    build_if = " ".join(str(jobs["build"].get("if", "")).split())
    assert build_if == "needs.plan.outputs.build_matrix != '[]'"

    core_supported_job = jobs["test-core-supported-python"]
    assert set(_job_needs("test-core-supported-python")) == {"plan", "build"}
    assert core_supported_job["strategy"]["matrix"]["python-version"] == ["3.13", "3.14"]
    assert core_supported_job["strategy"]["matrix"]["shard"] == [1, 2, 3, 4]
    core_supported_if = " ".join(str(core_supported_job.get("if", "")).split())
    assert "needs.plan.outputs.run_supported_python == 'true'" in core_supported_if
    assert "needs.plan.outputs.core_impacted == 'true'" in core_supported_if
    assert "needs.build.result == 'success'" in core_supported_if
    core_supported_steps = core_supported_job["steps"]
    core_supported_setup = next(
        s for s in core_supported_steps if s.get("uses") == SETUP_WORKSPACE_USES
    )
    assert core_supported_setup.get("with", {}).get("extra-groups") == "docs"
    core_supported_install = next(
        s for s in core_supported_steps if s.get("name") == "Install and Verify Built Wheels"
    )
    assert core_supported_install.get("if") == "needs.plan.outputs.build_matrix != '[]'"
    assert "scripts/install_and_verify_wheels.py" in core_supported_install["run"]
    assert "--target-package core" in core_supported_install["run"]
    core_supported_source_mode = next(
        s
        for s in core_supported_steps
        if s.get("name") == "Verify Intentional Source-Mode Execution"
    )
    assert core_supported_source_mode.get("if") == "needs.plan.outputs.build_matrix == '[]'"
    core_supported_run = next(
        s for s in core_supported_steps if s.get("name") == "Run Sharded Core Tests"
    )
    assert "python scripts/run_package_tests.py core" in core_supported_run["run"]
    assert "--shard-total 4" in core_supported_run["run"]

    supported_job = jobs["test-supported-python"]
    assert set(_job_needs("test-supported-python")) == {"plan", "build"}
    assert supported_job["strategy"]["matrix"]["python-version"] == ["3.13", "3.14"]
    assert (
        supported_job["strategy"]["matrix"]["package"]
        == "${{ fromJSON(needs.plan.outputs.plugin_matrix) }}"
    )
    supported_if = " ".join(str(supported_job.get("if", "")).split())
    assert "needs.plan.outputs.run_supported_python == 'true'" in supported_if
    assert "needs.plan.outputs.plugin_matrix != '[]'" in supported_if
    assert "needs.build.result == 'success'" in supported_if
    supported_steps = supported_job["steps"]
    supported_setup = next(s for s in supported_steps if s.get("uses") == SETUP_WORKSPACE_USES)
    assert supported_setup.get("with", {}).get("extra-groups") == "docs"
    supported_download = next(
        s for s in supported_steps if s.get("name") == "Download Built Artifacts"
    )
    assert supported_download.get("if") == "needs.plan.outputs.build_matrix != '[]'"
    supported_install = next(
        s for s in supported_steps if s.get("name") == "Install and Verify Built Wheels"
    )
    assert supported_install.get("if") == "needs.plan.outputs.build_matrix != '[]'"
    assert "scripts/install_and_verify_wheels.py" in supported_install["run"]
    assert '--target-package "$PACKAGE"' in supported_install["run"]
    supported_source_mode = next(
        s for s in supported_steps if s.get("name") == "Verify Intentional Source-Mode Execution"
    )
    assert supported_source_mode.get("if") == "needs.plan.outputs.build_matrix == '[]'"
    supported_run = next(s for s in supported_steps if s.get("name") == "Run Tests")
    assert 'python scripts/run_package_tests.py "$PACKAGE"' in supported_run["run"]

    consumption_if = " ".join(str(jobs["validate-package-consumption"].get("if", "")).split())
    assert "needs.plan.outputs.build_matrix != '[]'" in consumption_if
    assert "needs.plan.outputs.run_packaging == 'true'" in consumption_if

    docs_if = " ".join(str(jobs["docs"].get("if", "")).split())
    assert docs_if == "needs.plan.outputs.run_docs == 'true' || github.event_name != 'pull_request'"

    quality_runs = [s.get("run", "") for s in jobs["quality"]["steps"] if "run" in s]
    quality_joined = "\n".join(quality_runs)
    assert "ruff " not in quality_joined
    assert "typos" not in quality_joined
    assert "detect-secrets" not in quality_joined
    assert "run_secret_scan.py" not in quality_joined
    assert "pytest" not in quality_joined
    assert "python scripts/run_quality_gates.py" in quality_joined
    assert "--with-pre-commit" not in quality_joined
    assert "--enable=similarities" not in quality_joined
    assert "--fail-under" not in quality_joined
    assert "requirements-txt" not in quality_joined
    assert "--ignore-vuln" not in quality_joined
    assert "UV_NO_CONFIG" not in quality_joined
    assert "ModelEngine.generate_stubs" not in quality_joined
    assert "git diff --exit-code packages/core/src/imednet/models/" not in quality_joined
    for duplicated_pin in ('"pip-audit==', '"semgrep==', '"vulture==', '"pylint==', '"zizmor=='):
        assert duplicated_pin not in quality_joined

    for job_id, job in jobs.items():
        _assert_job_timeout_minutes(f"ci.yml:{job_id}", job)
        if job_id == "fast-checks":
            continue
        other_runs = "\n".join(s.get("run", "") for s in job.get("steps", []) if "run" in s)
        assert "ruff format" not in other_runs
        assert "ruff check" not in other_runs
        assert "typos --force-exclude" not in other_runs
        assert "detect-secrets" not in other_runs
        assert "run_secret_scan.py" not in other_runs

    plan_outputs = jobs["plan"]["outputs"]
    assert {
        "matrix",
        "core_impacted",
        "plugin_matrix",
        "build_matrix",
        "run_quality",
        "run_supported_python",
        "run_docs",
        "run_packaging",
        "run_integration",
        "run_fuzzing",
    } <= set(plan_outputs)
    assert "run_docs_pr" not in plan_outputs
    filter_step = next(s for s in jobs["plan"]["steps"] if s.get("id") == "filter")
    parsed_filters = yaml.safe_load(filter_step["with"]["filters"])
    export_patterns = parsed_filters["export_logic"]
    assert "packages/plugins-sinks/**" in export_patterns
    fuzz_patterns = parsed_filters["fuzzing"]
    assert "tests/core/test_fuzz.py" in fuzz_patterns
    assert "tests/core/corpora/**" in fuzz_patterns
    assert "tests/utils/verification_reporter.py" in fuzz_patterns
    assert "packages/*/pyproject.toml" in parsed_filters["packaging"]
    assert "docs_pr" not in parsed_filters

    changed_files_step = next(s for s in jobs["plan"]["steps"] if s.get("id") == "changed-files")
    assert (
        " ".join(str(changed_files_step.get("if", "")).split())
        == "github.event_name != 'workflow_dispatch'"
    )

    set_matrix_step = next(s for s in jobs["plan"]["steps"] if s.get("id") == "set-matrix")
    set_matrix_env = set_matrix_step.get("env", {})
    assert set_matrix_env.get("EVENT_NAME") == "${{ github.event_name }}"
    assert (
        set_matrix_env.get("ALL_CHANGED_FILES")
        == "${{ steps.changed-files.outputs.all_modified_files }}"
    )
    assert (
        set_matrix_env.get("ALL_OLD_NEW_RENAMED_FILES")
        == "${{ steps.changed-files.outputs.all_old_new_renamed_files }}"
    )
    assert "all_changed_files" not in str(set_matrix_env)
    set_matrix_run = str(set_matrix_step.get("run", ""))
    assert "ALL_OLD_NEW_RENAMED_FILES" in set_matrix_run
    assert "workflow_dispatch" in set_matrix_run
    assert "printf '' | python3 scripts/ci_plan.py" in set_matrix_run

    ci_gate = jobs["ci-gate"]
    ci_gate_if = " ".join(str(ci_gate.get("if", "")).split())
    assert ci_gate_if == "always() && !cancelled()"
    assert {
        "dependency-review",
        "plan",
        "fast-checks",
        "quality",
        "test-core",
        "core-coverage",
        "test-plugins",
        "workspace-contracts",
        "test-core-supported-python",
        "test-supported-python",
        "build",
        "validate-package-consumption",
        "integration-sandbox",
        "docs",
    } <= set(_job_needs("ci-gate"))
    assert "semantic-pr-title" not in _job_needs("ci-gate")
    ci_gate_runs = "\n".join(s.get("run", "") for s in ci_gate["steps"] if "run" in s)
    assert "failure" in ci_gate_runs and "cancelled" in ci_gate_runs
    assert "require_success dependency-review" in ci_gate_runs
    assert "require_success semantic-pr-title" not in ci_gate_runs

    dep_review = jobs["dependency-review"]
    assert dep_review["name"] == "Dependency Review"
    assert " ".join(str(dep_review.get("if", "")).split()) == "github.event_name == 'pull_request'"
    assert dep_review["permissions"] == {"contents": "read"}
    assert "pull-requests" not in dep_review["permissions"]
    dep_review_steps = dep_review["steps"]
    checkout_step = next(
        s for s in dep_review_steps if str(s.get("uses", "")).startswith("actions/checkout@")
    )
    assert checkout_step.get("with", {}).get("persist-credentials") is False
    dep_review_step = next(
        s
        for s in dep_review_steps
        if str(s.get("uses", "")).startswith("actions/dependency-review-action@")
    )
    assert (
        dep_review_step["uses"]
        == "actions/dependency-review-action@bbc44d14a204704ccc493733616cd1e93a0321ec"
    )
    dep_review_with = dep_review_step.get("with", {})
    assert dep_review_with.get("fail-on-severity") == "moderate"
    assert dep_review_with.get("license-check") is True
    denied_licenses = {
        lic.strip() for lic in str(dep_review_with.get("deny-licenses", "")).split(",")
    }
    assert {"GPL-2.0", "GPL-3.0", "AGPL-3.0", "LGPL-2.1", "LGPL-3.0"} <= denied_licenses
    allowed_license_purls = {
        purl.strip()
        for purl in str(dep_review_with.get("allow-dependencies-licenses", "")).split(",")
        if purl.strip()
    }
    assert allowed_license_purls == {
        "pkg:pypi/pylint",
        "pkg:pypi/astroid",
        "pkg:pypi/semgrep",
    }
    allowed_ghsas = {
        ghsa.strip()
        for ghsa in str(dep_review_with.get("allow-ghsas", "")).split(",")
        if ghsa.strip()
    }
    expected_semgrep_ghsas = {
        "GHSA-5h93-6whr-6q8j",
        "GHSA-84m7-p3x7-pcfv",
        "GHSA-qx49-fqc8-xw99",
        "GHSA-rwrf-2pqf-9j8j",
        "GHSA-w4fh-qvv9-3v23",
        "GHSA-53pm-wgxf-c6qf",
        "GHSA-5fhc-4v76-7q52",
    }
    assert allowed_ghsas == expected_semgrep_ghsas
    security_exceptions_text = (ROOT / "docs/reference/security_exceptions.rst").read_text(
        encoding="utf-8"
    )
    for ghsa in expected_semgrep_ghsas:
        assert ghsa in security_exceptions_text, (
            f"{ghsa} must be documented in security_exceptions.rst"
        )
    assert dep_review_with.get("comment-summary-in-pr") == "never"

    build_steps = jobs["build"]["steps"]
    build_step = next(s for s in build_steps if s.get("name") == "Build Workspace Packages")
    assert "Skipping" not in build_step["run"]
    assert "for package in packages/*;" not in build_step["run"]
    assert 'packages/*/dist' not in build_step["run"]
    assert "scripts/tighten_dependencies.py --verify-wheels" in build_step["run"]
    upload_steps = [
        s for s in build_steps if str(s.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    expected_upload_guards = {
        "dist-core": "contains(fromJSON(needs.plan.outputs.build_matrix), 'core')",
        "dist-workflows": "contains(fromJSON(needs.plan.outputs.build_matrix), 'plugins-workflows')",
        "dist-providers": "contains(fromJSON(needs.plan.outputs.build_matrix), 'providers-airflow')",
        "dist-sinks": "contains(fromJSON(needs.plan.outputs.build_matrix), 'plugins-sinks')",
        "dist-tui": "contains(fromJSON(needs.plan.outputs.build_matrix), 'plugins-tui')",
    }
    assert {s["with"]["name"]: s.get("if") for s in upload_steps} == expected_upload_guards

    run_core_step = next(
        s for s in jobs["test-core"]["steps"] if s.get("name") == "Run Sharded Core Tests"
    )
    assert "python scripts/run_package_tests.py core" in run_core_step["run"]
    assert "--shard-index" in run_core_step["run"]
    assert "--shard-total 4" in run_core_step["run"]
    assert "--ignore-glob=*sinks*" not in run_core_step["run"]
    assert "hatch run" not in run_core_step["run"]
    assert "-eq 5" not in run_core_step["run"]

    run_plugins_step = next(
        s for s in jobs["test-plugins"]["steps"] if s.get("name") == "Run Tests"
    )
    assert 'python scripts/run_package_tests.py "$PACKAGE"' in run_plugins_step["run"]
    assert "--ignore-glob=*sinks*" not in run_plugins_step["run"]
    assert "hatch run" not in run_plugins_step["run"]
    assert "Passing gracefully" not in run_plugins_step["run"]
    assert "-eq 5" not in run_plugins_step["run"]


def test_ci_uses_canonical_full_verification():
    project, hooks, typos_cfg, pipeline = _load_guardrail_manifests()
    assert not (ROOT / "scripts/run_secret_scan.py").exists()
    assert set(project["project"]["dependencies"]) == {
        "imednet",
        "imednet-workflows",
        "apache-airflow-providers-imednet",
        "imednet-plugins-sinks",
        "imednet-tui",
    }
    assert "optional-dependencies" not in project["project"]
    assert {"dev", "docs"} <= set(project["dependency-groups"])
    assert any(d.startswith("mypy") for d in project["dependency-groups"]["dev"])
    assert not any(d.startswith("mypy") for d in project["dependency-groups"]["docs"])
    assert project["tool"]["uv"]["default-groups"] == ["dev"]
    default_env = project["tool"]["hatch"]["envs"]["default"]
    assert default_env.get("detached") is True
    assert "dependencies" not in default_env
    assert "dependency-groups" not in default_env

    scripts = default_env["scripts"]
    assert scripts["verify"] == ["verify-static", "verify-tests"]
    assert "docs" not in scripts["verify"]
    assert (
        scripts["verify-static"]
        == "uv run --locked --all-packages --all-extras python scripts/run_quality_gates.py --with-pre-commit"
    )
    assert (
        scripts["verify-tests"]
        == "uv run --locked --all-packages --all-extras --group docs python scripts/run_package_tests.py --all"
    )
    assert (
        scripts["test"]
        == "uv run --locked --all-packages --all-extras --group docs pytest --ignore=tests/live/ {args}"
    )

    _assert_guardrail_contract(project, hooks, typos_cfg, pipeline)

    steps = pipeline["jobs"]["quality"]["steps"]
    run_blocks = [s.get("run", "") for s in steps if "run" in s]
    assert any(s.get("uses") == SETUP_WORKSPACE_USES for s in steps)
    assert any("python scripts/run_quality_gates.py" in r for r in run_blocks)
    assert not any("pytest" in r for r in run_blocks)
    assert not any("ruff " in r for r in run_blocks)
    assert not any("typos" in r for r in run_blocks)
    assert not any("run_secret_scan.py" in r for r in run_blocks)
    assert not any("pip install" in r for r in run_blocks)
    assert not any("hatch run" in r for r in run_blocks)
    assert not any("build_docs.py" in r for r in run_blocks)

    test_steps = pipeline["jobs"]["test-plugins"]["steps"]
    test_setup_step = next(s for s in test_steps if s.get("uses") == SETUP_WORKSPACE_USES)
    assert test_setup_step.get("with", {}).get("extra-groups") == "docs"
    run_tests_step = next(s for s in test_steps if s.get("name") == "Run Tests")
    assert 'python scripts/run_package_tests.py "$PACKAGE"' in run_tests_step["run"]
    assert "hatch run" not in run_tests_step["run"]
    assert "Passing gracefully" not in run_tests_step["run"]
    assert "-eq 5" not in run_tests_step["run"]

    assurance = yaml.safe_load(
        (ROOT / ".github/workflows/main-assurance.yml").read_text(encoding="utf-8")
    )
    assert "test" not in assurance["jobs"]
    assurance_plan_outputs = assurance["jobs"]["plan"]["outputs"]
    assert "matrix" in assurance_plan_outputs
    assert "core_impacted" in assurance_plan_outputs
    assert "plugin_matrix" in assurance_plan_outputs

    assurance_core = assurance["jobs"]["test-core"]
    assert assurance_core["strategy"]["matrix"]["python-version"] == ["3.12", "3.13", "3.14"]
    assert assurance_core["strategy"]["matrix"]["shard"] == [1, 2, 3, 4]
    assurance_core_steps = assurance_core["steps"]
    assurance_core_setup = next(
        s for s in assurance_core_steps if s.get("uses") == SETUP_WORKSPACE_USES
    )
    assert assurance_core_setup.get("with", {}).get("extra-groups") == "docs"
    core_download_step = next(
        s for s in assurance_core_steps if s.get("name") == "Download Built Artifacts"
    )
    assert core_download_step.get("if") == "needs.plan.outputs.build_matrix != '[]'"
    assurance_core_run = next(
        s for s in assurance_core_steps if s.get("name") == "Run Sharded Core Tests"
    )
    assert "python scripts/run_package_tests.py core" in assurance_core_run["run"]
    assert '--shard-index "$SHARD_INDEX"' in assurance_core_run["run"]
    assert "--shard-total 4" in assurance_core_run["run"]
    assert "--cov-fail-under 0" in assurance_core_run["run"]

    assurance_cov_steps = assurance["jobs"]["core-coverage"]["steps"]
    assurance_cov_run = next(
        s for s in assurance_cov_steps if s.get("name") == "Combine Coverage and Enforce 90% Gate"
    )
    assert "coverage combine" in assurance_cov_run["run"]
    assert "coverage report --fail-under=90" in assurance_cov_run["run"]

    assurance_plugin_steps = assurance["jobs"]["test-plugins"]["steps"]
    assurance_plugin_setup = next(
        s for s in assurance_plugin_steps if s.get("uses") == SETUP_WORKSPACE_USES
    )
    assert assurance_plugin_setup.get("with", {}).get("extra-groups") == "docs"
    plugin_download_step = next(
        s for s in assurance_plugin_steps if s.get("name") == "Download Built Artifacts"
    )
    assert plugin_download_step.get("if") == "needs.plan.outputs.build_matrix != '[]'"
    assurance_plugin_run = next(s for s in assurance_plugin_steps if s.get("name") == "Run Tests")
    assert 'python scripts/run_package_tests.py "$PACKAGE"' in assurance_plugin_run["run"]


def test_ci_docs_job_enforces_clean_working_tree_and_validation():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    docs_deps = project["dependency-groups"]["docs"]
    assert not any("sphinx-thebe" in dep for dep in docs_deps)
    ci_wf = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    assurance_wf = yaml.safe_load(
        (ROOT / ".github/workflows/main-assurance.yml").read_text(encoding="utf-8")
    )
    ci_docs_job = ci_wf["jobs"]["docs"]
    assert (
        ci_docs_job.get("if")
        == "needs.plan.outputs.run_docs == 'true' || github.event_name != 'pull_request'"
    )
    assert "run_docs_pr" not in ci_wf["jobs"]["plan"]["outputs"]
    ci_filter_step = next(s for s in ci_wf["jobs"]["plan"]["steps"] if s.get("id") == "filter")
    ci_parsed_filters = yaml.safe_load(ci_filter_step["with"]["filters"])
    assert "docs_pr" not in ci_parsed_filters
    ci_gate_env = ci_wf["jobs"]["ci-gate"]["steps"][0].get("env", {})
    assert ci_gate_env.get("RUN_DOCS") == "${{ needs.plan.outputs.run_docs }}"
    assert "RUN_DOCS_PR" not in ci_gate_env
    docs_job = assurance_wf["jobs"]["docs"]
    docs_if = " ".join(str(docs_job.get("if", "")).split())
    assert docs_if == (
        "needs.plan.outputs.run_docs == 'true' || "
        "(github.event_name == 'workflow_dispatch' && "
        "inputs.capture_assets != true && inputs.run_deep_fuzzing != true)"
    )
    steps = docs_job["steps"]
    run_blocks = [s.get("run", "") for s in steps if "run" in s]
    setup_step = next(s for s in steps if s.get("uses") == SETUP_WORKSPACE_USES)
    assert setup_step.get("with", {}).get("extra-groups") == "docs"
    build_docs_idx, build_docs_step = next(
        (idx, s)
        for idx, s in enumerate(steps)
        if s.get("name") == "Build and Validate Documentation"
    )
    build_docs_run = build_docs_step["run"]
    assert (
        "uv run --group docs python scripts/build_docs.py --mypy-cache-dir .mypy_cache/docs"
        in build_docs_run
    )

    ci_build_docs_step = next(
        s for s in ci_docs_job["steps"] if s.get("name") == "Build and Validate Documentation"
    )
    assert ci_build_docs_step.get("env", {}).get("EVENT_NAME") == "${{ github.event_name }}"
    assert (
        "uv run --group docs python scripts/build_docs.py"
        " --skip-linkcheck --mypy-cache-dir .mypy_cache/docs" in ci_build_docs_step["run"]
    )

    restore_mypy_steps = [
        (idx, s)
        for idx, s in enumerate(steps)
        if s.get("uses", "").startswith("actions/cache/restore@")
        and s.get("with", {}).get("path") == ".mypy_cache/docs"
    ]
    assert len(restore_mypy_steps) == 1
    restore_mypy_idx, restore_mypy_step = restore_mypy_steps[0]
    restore_mypy_id = restore_mypy_step.get("id")
    assert restore_mypy_id
    expected_docs_mypy_key = (
        "mypy-docs-${{ runner.os }}-py3.13-${{ hashFiles('uv.lock', 'pyproject.toml') }}"
    )
    assert restore_mypy_step.get("with", {}).get("key") == expected_docs_mypy_key
    assert "restore-keys" not in restore_mypy_step.get("with", {})

    ci_docs_steps = ci_docs_job["steps"]
    ci_build_docs_idx = next(
        idx
        for idx, s in enumerate(ci_docs_steps)
        if s.get("name") == "Build and Validate Documentation"
    )
    ci_restore_mypy_steps = [
        (idx, s)
        for idx, s in enumerate(ci_docs_steps)
        if s.get("uses", "").startswith("actions/cache/restore@")
        and s.get("with", {}).get("path") == ".mypy_cache/docs"
    ]
    assert len(ci_restore_mypy_steps) == 1
    ci_restore_mypy_idx, ci_restore_mypy_step = ci_restore_mypy_steps[0]
    assert ci_restore_mypy_step.get("name") == "Restore Docs Mypy Cache"
    assert ci_restore_mypy_step.get("with", {}).get("key") == expected_docs_mypy_key
    assert "restore-keys" not in ci_restore_mypy_step.get("with", {})
    assert ci_restore_mypy_idx < ci_build_docs_idx

    save_mypy_steps = [
        (idx, s)
        for idx, s in enumerate(steps)
        if s.get("uses", "").startswith("actions/cache/save@")
        and s.get("with", {}).get("path") == ".mypy_cache/docs"
    ]
    assert len(save_mypy_steps) == 1
    save_mypy_idx, save_mypy_step = save_mypy_steps[0]
    assert save_mypy_step.get("with", {}).get("key") == expected_docs_mypy_key
    save_mypy_cond = str(save_mypy_step.get("if", ""))
    assert "github.event_name == 'push'" in save_mypy_cond
    assert "github.ref == 'refs/heads/main'" in save_mypy_cond
    assert f"steps.{restore_mypy_id}.outputs.cache-hit != 'true'" in save_mypy_cond
    assert restore_mypy_idx < build_docs_idx < save_mypy_idx
    assert any("scripts/verify_pyodide_tutorials.py" in r for r in run_blocks)
    assert not any("playwright install --with-deps" in r for r in run_blocks)
    assert not any("pip install" in r for r in run_blocks)
    assert not any("hatch run" in r for r in run_blocks)

    assert not any("playwright==" in r for r in run_blocks)
    assert not any("--with" in r and "playwright" in r for r in run_blocks)

    resolve_pw_steps = [
        (idx, s)
        for idx, s in enumerate(steps)
        if s.get("id") == "playwright-version" and "GITHUB_OUTPUT" in s.get("run", "")
    ]
    assert len(resolve_pw_steps) == 1
    resolve_pw_idx, resolve_pw_step = resolve_pw_steps[0]
    resolve_pw_run = resolve_pw_step["run"]
    assert "uv.lock" in resolve_pw_run or "pyproject.toml" in resolve_pw_run
    assert "${{" not in resolve_pw_run
    expected_playwright_key = (
        "playwright-chromium-${{ runner.os }}-${{ steps.playwright-version.outputs.version }}"
    )

    restore_playwright_steps = [
        (idx, s)
        for idx, s in enumerate(steps)
        if s.get("uses", "").startswith("actions/cache/restore@")
        and s.get("with", {}).get("path") == "~/.cache/ms-playwright"
    ]
    assert len(restore_playwright_steps) == 1
    restore_idx, restore_step = restore_playwright_steps[0]
    restore_id = restore_step.get("id")
    assert restore_id
    assert restore_step.get("with", {}).get("key") == expected_playwright_key
    assert "restore-keys" not in restore_step.get("with", {})

    cache_miss_expr = f"steps.{restore_id}.outputs.cache-hit != 'true'"
    install_bin_steps = [
        (idx, s) for idx, s in enumerate(steps) if "playwright install chromium" in s.get("run", "")
    ]
    assert len(install_bin_steps) == 1
    install_bin_idx, install_bin_step = install_bin_steps[0]
    assert install_bin_step.get("if") == cache_miss_expr
    assert (
        "uv run --locked --inexact --only-group playwright playwright install chromium"
        in install_bin_step["run"]
    )

    save_playwright_steps = [
        (idx, s)
        for idx, s in enumerate(steps)
        if s.get("uses", "").startswith("actions/cache/save@")
        and s.get("with", {}).get("path") == "~/.cache/ms-playwright"
    ]
    assert len(save_playwright_steps) == 1
    save_idx, save_step = save_playwright_steps[0]
    save_cond = str(save_step.get("if", ""))
    assert "github.event_name == 'push'" in save_cond
    assert "github.ref == 'refs/heads/main'" in save_cond
    assert cache_miss_expr in save_cond
    assert save_step.get("with", {}).get("key") == expected_playwright_key

    install_deps_steps = [
        (idx, s)
        for idx, s in enumerate(steps)
        if "playwright install-deps chromium" in s.get("run", "")
    ]
    assert len(install_deps_steps) == 1
    install_deps_idx, install_deps_step = install_deps_steps[0]
    assert "if" not in install_deps_step
    assert (
        "uv run --locked --inexact --only-group playwright playwright install-deps chromium"
        in install_deps_step["run"]
    )

    verify_tutorials_idx, verify_tutorials_step = next(
        (idx, s)
        for idx, s in enumerate(steps)
        if "scripts/verify_pyodide_tutorials.py" in s.get("run", "")
    )
    assert (
        "uv run --locked --inexact --only-group playwright python "
        "scripts/verify_pyodide_tutorials.py"
    ) in verify_tutorials_step["run"]
    docs_a11y_step = next(
        s for s in steps if "tests/unit/test_docs_accessibility.py" in s.get("run", "")
    )
    assert "uv run --locked --inexact --group playwright pytest" in docs_a11y_step["run"]
    assert resolve_pw_idx < restore_idx < install_bin_idx < save_idx < verify_tutorials_idx
    assert resolve_pw_idx < restore_idx < install_deps_idx < verify_tutorials_idx

    ci_docs_steps = ci_docs_job["steps"]
    ci_docs_run_blocks = [s.get("run", "") for s in ci_docs_steps if "run" in s]
    assert not any("playwright==" in r for r in ci_docs_run_blocks)
    assert not any("--with" in r and "playwright" in r for r in ci_docs_run_blocks)
    ci_resolve_pw_steps = [
        (idx, s)
        for idx, s in enumerate(ci_docs_steps)
        if s.get("id") == "playwright-version" and "GITHUB_OUTPUT" in s.get("run", "")
    ]
    assert len(ci_resolve_pw_steps) == 1
    ci_resolve_pw_idx, ci_resolve_pw_step = ci_resolve_pw_steps[0]
    assert "${{" not in ci_resolve_pw_step["run"]
    ci_restore_pw_steps = [
        (idx, s)
        for idx, s in enumerate(ci_docs_steps)
        if s.get("uses", "").startswith("actions/cache/restore@")
        and s.get("with", {}).get("path") == "~/.cache/ms-playwright"
    ]
    assert len(ci_restore_pw_steps) == 1
    ci_restore_pw_idx, ci_restore_pw_step = ci_restore_pw_steps[0]
    assert ci_resolve_pw_idx < ci_restore_pw_idx
    assert ci_restore_pw_step.get("with", {}).get("key") == expected_playwright_key
    assert "restore-keys" not in ci_restore_pw_step.get("with", {})
    assert any(
        "uv run --locked --inexact --only-group playwright playwright install chromium" in r
        for r in ci_docs_run_blocks
    )
    assert any(
        "uv run --locked --inexact --only-group playwright playwright install-deps chromium" in r
        for r in ci_docs_run_blocks
    )
    assert any(
        "uv run --locked --inexact --only-group playwright python "
        "scripts/verify_pyodide_tutorials.py" in r
        for r in ci_docs_run_blocks
    )
    assert any(
        "uv run --locked --inexact --group playwright pytest" in r for r in ci_docs_run_blocks
    )

    capture_steps = assurance_wf["jobs"]["capture-assets"]["steps"]
    capture_run_blocks = [s.get("run", "") for s in capture_steps if "run" in s]
    capture_setup_step = next(s for s in capture_steps if s.get("uses") == SETUP_WORKSPACE_USES)
    assert capture_setup_step.get("with", {}).get("extra-groups") == "docs"
    assert not any("playwright install --with-deps" in r for r in capture_run_blocks)
    assert not any("pip install" in r for r in capture_run_blocks)
    assert not any("playwright==" in r for r in capture_run_blocks)
    assert not any("--with" in r and "playwright" in r for r in capture_run_blocks)

    capture_resolve_pw_steps = [
        (idx, s)
        for idx, s in enumerate(capture_steps)
        if s.get("id") == "playwright-version" and "GITHUB_OUTPUT" in s.get("run", "")
    ]
    assert len(capture_resolve_pw_steps) == 1
    capture_resolve_pw_idx, capture_resolve_pw_step = capture_resolve_pw_steps[0]
    assert "${{" not in capture_resolve_pw_step["run"]

    capture_restore_steps = [
        (idx, s)
        for idx, s in enumerate(capture_steps)
        if s.get("uses", "").startswith("actions/cache/restore@")
        and s.get("with", {}).get("path") == "~/.cache/ms-playwright"
    ]
    assert len(capture_restore_steps) == 1
    capture_restore_idx, capture_restore_step = capture_restore_steps[0]
    capture_restore_id = capture_restore_step.get("id")
    assert capture_restore_id
    assert capture_restore_step.get("with", {}).get("key") == expected_playwright_key
    assert "restore-keys" not in capture_restore_step.get("with", {})

    capture_cache_miss_expr = f"steps.{capture_restore_id}.outputs.cache-hit != 'true'"
    capture_install_bin_steps = [
        (idx, s)
        for idx, s in enumerate(capture_steps)
        if "playwright install chromium" in s.get("run", "")
    ]
    assert len(capture_install_bin_steps) == 1
    capture_install_bin_idx, capture_install_bin_step = capture_install_bin_steps[0]
    assert capture_install_bin_step.get("if") == capture_cache_miss_expr
    assert (
        "uv run --locked --inexact --only-group playwright playwright install chromium"
        in capture_install_bin_step["run"]
    )

    capture_install_deps_steps = [
        (idx, s)
        for idx, s in enumerate(capture_steps)
        if "playwright install-deps chromium" in s.get("run", "")
    ]
    assert len(capture_install_deps_steps) == 1
    capture_install_deps_idx, capture_install_deps_step = capture_install_deps_steps[0]
    assert "if" not in capture_install_deps_step
    assert (
        "uv run --locked --inexact --only-group playwright playwright install-deps chromium"
        in capture_install_deps_step["run"]
    )

    capture_script_steps = [
        (idx, s)
        for idx, s in enumerate(capture_steps)
        if "scripts/capture_readme_assets.py" in s.get("run", "")
    ]
    assert len(capture_script_steps) == 1
    capture_script_idx, capture_script_step = capture_script_steps[0]
    capture_script_run = capture_script_step["run"]
    assert (
        "uv run --locked --inexact --group docs --group playwright python "
        "scripts/capture_readme_assets.py"
    ) in capture_script_run
    assert "--no-project" not in capture_script_run
    assert "--skip-web" not in capture_script_run
    assert "--skip-tui" not in capture_script_run
    assert (
        capture_resolve_pw_idx < capture_restore_idx < capture_install_bin_idx < capture_script_idx
    )
    assert (
        capture_resolve_pw_idx < capture_restore_idx < capture_install_deps_idx < capture_script_idx
    )

    assert any(
        "git diff --exit-code docs/" in r and "git status --porcelain" in r for r in run_blocks
    )
    assert any(
        s.get("uses", "").startswith("actions/upload-artifact@")
        and s.get("if") == "github.event_name == 'pull_request'"
        and s.get("with", {}).get("path") == "docs/_build/html"
        for s in ci_docs_job["steps"]
    )
    assert any(
        s.get("uses", "").startswith("actions/upload-pages-artifact@")
        and "github.ref == 'refs/heads/main'" in " ".join(str(s.get("if", "")).split())
        and (
            "(github.event_name == 'push' || github.event_name == 'schedule' || "
            "(github.event_name == 'workflow_dispatch' && "
            "inputs.capture_assets != true && inputs.run_deep_fuzzing != true))"
        )
        in " ".join(str(s.get("if", "")).split())
        and s.get("with", {}).get("path") == "docs/_build/html"
        for s in steps
    )


def _assert_all_plan_run_outputs_consumed(wf_name: str, wf: dict) -> None:
    plan_outputs = wf["jobs"]["plan"].get("outputs", {})
    run_flags = sorted(key for key in plan_outputs if key.startswith("run_"))
    assert run_flags, f"{wf_name}:plan must export at least one run_* output"

    execution_jobs_yaml = yaml.safe_dump(
        {
            job_id: job
            for job_id, job in wf["jobs"].items()
            if job_id not in {"plan", "assurance-gate"}
        }
    )
    for flag in run_flags:
        expected_ref = f"needs.plan.outputs.{flag}"
        assert expected_ref in execution_jobs_yaml, (
            f"{wf_name}:plan exports unused output {flag!r}; no execution job references {expected_ref}"
        )


def test_ci_deploy_docs_gates_and_manual_dispatch():
    assurance = yaml.safe_load(
        (ROOT / ".github/workflows/main-assurance.yml").read_text(encoding="utf-8")
    )
    triggers = _workflow_triggers(assurance)
    assert "push" in triggers
    assert "schedule" in triggers
    assert "workflow_dispatch" in triggers

    _assert_all_plan_run_outputs_consumed("main-assurance.yml", assurance)
    mutated = copy.deepcopy(assurance)
    mutated["jobs"]["plan"]["outputs"]["run_orphaned_check"] = "true"
    with pytest.raises(AssertionError, match="run_orphaned_check"):
        _assert_all_plan_run_outputs_consumed("main-assurance.yml", mutated)

    concurrency = assurance["concurrency"]
    assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'push' }}"
    concurrency_group = " ".join(str(concurrency["group"]).split())
    assert re.search(r"\$\{\{\s*github\.event_name\s*\}\}", concurrency_group), (
        "main-assurance.yml concurrency.group must include ${{ github.event_name }} "
        "outside the workflow_dispatch tools ternary so push and schedule cannot share a group"
    )
    assert (
        "github.event_name == 'workflow_dispatch' && "
        "(inputs.capture_assets == true || inputs.run_deep_fuzzing == true)"
    ) in concurrency_group
    assert "'tools'" in concurrency_group
    assert "'assurance'" in concurrency_group

    expected_assurance_guard = (
        "github.event_name != 'workflow_dispatch' || "
        "(inputs.capture_assets != true && inputs.run_deep_fuzzing != true)"
    )
    assert " ".join(str(assurance["jobs"]["plan"].get("if", "")).split()) == (
        expected_assurance_guard
    )
    assert " ".join(str(assurance["jobs"]["scorecard"].get("if", "")).split()) == (
        expected_assurance_guard
    )
    build_if = " ".join(str(assurance["jobs"]["build"].get("if", "")).split())
    assert build_if == (
        "needs.plan.result == 'success' && "
        "(needs.plan.outputs.build_matrix != '[]' || github.event_name != 'push')"
    )
    assert " ".join(str(assurance["jobs"]["deep-fuzzing"].get("if", "")).split()) == (
        "github.event_name == 'schedule' || "
        "(github.event_name == 'workflow_dispatch' && inputs.run_deep_fuzzing == true)"
    )
    assert " ".join(str(assurance["jobs"]["capture-assets"].get("if", "")).split()) == (
        "github.event_name == 'workflow_dispatch' && inputs.capture_assets == true"
    )

    gate = assurance["jobs"]["assurance-gate"]
    assert gate["name"] == "Assurance Gate"
    assert gate["permissions"] == {}
    gate_if = " ".join(str(gate.get("if", "")).split())
    assert gate_if == f"always() && !cancelled() && ({expected_assurance_guard})"
    gate_needs = set(gate["needs"])
    assert gate_needs == {
        "plan",
        "fast-checks",
        "quality",
        "build",
        "test-core",
        "core-coverage",
        "test-plugins",
        "workspace-contracts",
        "validate-package-consumption",
        "integration-sandbox",
        "docs",
    }
    assert gate_needs.isdisjoint({"scorecard", "deep-fuzzing", "capture-assets", "deploy-docs"})

    deploy = assurance["jobs"]["deploy-docs"]
    assert deploy["concurrency"] == {
        "group": "pages",
        "cancel-in-progress": False,
    }
    needs = set(deploy["needs"])
    assert "global-lint" not in needs
    assert "test" not in needs
    assert needs.isdisjoint({"scorecard", "deep-fuzzing", "capture-assets"})
    assert {"assurance-gate", "fast-checks", "docs"} <= needs
    cond = " ".join(str(deploy["if"]).split())
    assert "needs.assurance-gate.result == 'success'" in cond
    assert "needs.docs.result == 'success'" in cond
    assert "needs.fast-checks.result == 'success'" in cond
    assert "!contains(needs.*.result, 'failure')" in cond
    assert "!contains(needs.*.result, 'cancelled')" in cond
    assert "github.ref == 'refs/heads/main'" in cond
    assert (
        "(github.event_name == 'push' || github.event_name == 'schedule' || "
        "(github.event_name == 'workflow_dispatch' && "
        "inputs.capture_assets != true && inputs.run_deep_fuzzing != true))"
    ) in cond


def test_ruff_versions_and_metadata_are_consistent():
    project, hooks, typos_cfg, pipeline = _load_guardrail_manifests()
    _assert_guardrail_contract(project, hooks, typos_cfg, pipeline)

    pinned_ruff = next(d for d in project["dependency-groups"]["dev"] if d.startswith("ruff=="))
    assert re.fullmatch(r"\d+\.\d+(?:\.\d+)?", pinned_ruff.split("==")[1])
    assert "dependencies" not in project["tool"]["hatch"]["envs"]["lint"]

    pinned_typos = next(d for d in project["dependency-groups"]["dev"] if d.startswith("typos=="))
    assert re.fullmatch(r"\d+\.\d+(?:\.\d+)?", pinned_typos.split("==")[1])

    external_repos = [repo["repo"] for repo in hooks["repos"] if repo.get("repo") != "local"]
    assert not any("ruff-pre-commit" in r for r in external_repos)
    assert not any("crate-ci/typos" in r for r in external_repos)
    local_repo = next(repo for repo in hooks["repos"] if repo["repo"] == "local")
    local_hooks_by_id = {h["id"]: h for h in local_repo["hooks"]}
    for hook_id in ("ruff-check", "ruff-format", "typos", "zizmor"):
        assert hook_id in local_hooks_by_id
        assert "uv run --locked" in local_hooks_by_id[hook_id]["entry"]

    manifests = sorted((ROOT / "packages").glob("*/pyproject.toml"))
    assert len(manifests) == 5
    canonical_docs_url = "https://fderuiter.github.io/imednet-toolkit/"
    for path in manifests:
        metadata = tomllib.loads(path.read_text(encoding="utf-8"))["project"]
        assert metadata["requires-python"] == ">=3.12,<3.15"
        assert metadata["urls"]["repository"] == "https://github.com/fderuiter/imednet-toolkit"
        assert metadata["urls"]["documentation"] == canonical_docs_url

    core_readme = (ROOT / "packages/core/README.md").read_text(encoding="utf-8")
    assert canonical_docs_url in core_readme
    assert "imednet-python-sdk" not in core_readme


def test_odm_emitter_uses_only_xml_building_operations():
    import ast

    path = ROOT / "packages/core/src/imednet/datadict/emit.py"
    tree = ast.parse(path.read_text())
    uses = {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "ET"
    }
    assert uses <= {"Element", "SubElement", "register_namespace", "indent", "tostring"}


def test_ci_quality_job_verifies_model_type_stubs():
    from scripts.run_quality_gates import build_commands, load_tool_pins

    pipeline = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    steps = pipeline["jobs"]["quality"]["steps"]
    quality_joined = "\n".join(s.get("run", "") for s in steps if "run" in s)
    assert "python scripts/run_quality_gates.py" in quality_joined
    assert "ModelEngine.generate_stubs" not in quality_joined
    assert "git diff --exit-code packages/core/src/imednet/models/" not in quality_joined

    commands = build_commands(load_tool_pins(ROOT / "pyproject.toml"))
    rendered = [" ".join(cmd) for _, cmd in commands]
    assert sum("imednet.models.engine --check" in cmd for cmd in rendered) == 1
    assert sum("imednet.models.engine --typecheck" in cmd for cmd in rendered) == 1
    assert (
        sum(
            "zizmor --persona=auditor --offline --no-progress --collect workflows actions" in cmd
            for cmd in rendered
        )
        == 1
    )


def test_copilot_and_consumption_workflows_use_canonical_uv_sync():
    copilot = yaml.safe_load(
        (ROOT / ".github/workflows/copilot-setup-steps.yml").read_text(encoding="utf-8")
    )
    copilot_triggers = _workflow_triggers(copilot)
    assert "workflow_dispatch" in copilot_triggers
    assert copilot_triggers["push"]["branches"] == ["main"]
    assert ".github/workflows/copilot-setup-steps.yml" in copilot_triggers["push"]["paths"]
    assert ".github/workflows/copilot-setup-steps.yml" in copilot_triggers["pull_request"]["paths"]
    assert set(copilot_triggers["pull_request"]["types"]) == {
        "opened",
        "synchronize",
        "reopened",
        "closed",
    }
    assert copilot["concurrency"] == {
        "group": "${{ github.workflow }}-${{ github.event.pull_request.number || github.ref }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }
    copilot_job = copilot["jobs"]["copilot-setup-steps"]
    assert " ".join(str(copilot_job.get("if", "")).split()) == (
        "github.event_name != 'pull_request' || github.event.action != 'closed'"
    )
    copilot_steps = copilot_job["steps"]
    assert any(s.get("uses") == SETUP_WORKSPACE_USES for s in copilot_steps)

    pipeline = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    assert "validate-extras" not in pipeline["jobs"]

    consumption_job = pipeline["jobs"]["validate-package-consumption"]
    assert set(consumption_job["needs"]) == {"plan", "build"}
    consumption_if = " ".join(str(consumption_job.get("if", "")).split())
    assert "needs.plan.outputs.build_matrix != '[]'" in consumption_if
    assert "needs.plan.outputs.run_packaging == 'true'" in consumption_if

    consumption_steps = consumption_job["steps"]
    download_step = next(
        s for s in consumption_steps if s.get("name") == "Download Built Artifacts"
    )
    assert download_step.get("if") == "needs.plan.outputs.build_matrix != '[]'"
    assert download_step.get("uses", "").startswith("actions/download-artifact@")

    consumption_runs = [s.get("run", "") for s in consumption_steps if "run" in s]
    assert any(s.get("uses") == SETUP_WORKSPACE_USES for s in consumption_steps)
    assert any(
        "scripts/validate_package_consumption.py --wheel-dir dist" in r for r in consumption_runs
    )
    assert not any("pip install" in r for r in consumption_runs)


def test_ci_export_filter_includes_sinks_and_schedules_integration_sandbox():
    for wf_name in ("ci.yml", "main-assurance.yml"):
        pipeline = yaml.safe_load(
            (ROOT / ".github/workflows" / wf_name).read_text(encoding="utf-8")
        )
        plan_job = pipeline["jobs"]["plan"]
        assert plan_job["outputs"]["run_integration"] == "${{ steps.filter.outputs.export_logic }}"

        filter_step = next(s for s in plan_job["steps"] if s.get("id") == "filter")
        filters = yaml.safe_load(filter_step["with"]["filters"])
        export_patterns = filters["export_logic"]
        assert "packages/plugins-sinks/**" in export_patterns

        sink_file = PurePosixPath("packages/plugins-sinks/src/imednet_sinks/warehouse.py")
        assert any(
            sink_file.match(pattern) or str(sink_file).startswith("packages/plugins-sinks/")
            for pattern in export_patterns
            if pattern == "packages/plugins-sinks/**"
        )

        sandbox_job = pipeline["jobs"]["integration-sandbox"]
        assert sandbox_job["needs"] == ["plan"]
        assert sandbox_job["permissions"] == {"contents": "read"}
        sandbox_if = " ".join(str(sandbox_job["if"]).split())
        assert "needs.plan.outputs.run_integration == 'true'" in sandbox_if
        assert "needs.plan.outputs.matrix != '[]'" in sandbox_if
        if wf_name == "ci.yml":
            assert "github.event_name == 'workflow_dispatch'" in sandbox_if
        if wf_name == "main-assurance.yml":
            assert "github.event_name == 'schedule'" in sandbox_if
            assert "github.event_name == 'push'" in sandbox_if

        fast_checks_job = pipeline["jobs"]["fast-checks"]
        assert fast_checks_job["needs"] == ["plan"]
        hygiene_step = next(
            s
            for s in fast_checks_job["steps"]
            if s.get("name") == "Run README & Root Hygiene Checks"
        )
        assert hygiene_step["run"].strip() == "python scripts/run_fast_hygiene_checks.py", wf_name
        fuzz_step = next(
            s for s in fast_checks_job["steps"] if "25,000 iterations" in s.get("name", "")
        )
        assert (
            fuzz_step["if"]
            == "needs.plan.outputs.build_matrix != '[]' || needs.plan.outputs.run_fuzzing == 'true'"
        )


@pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("jq") is None,
    reason="Bash and jq are needed for workflow scripts",
)
def test_ci_build_scopes_to_build_matrix_and_run_tests_propagates_exit_code_5(tmp_path: Path):
    pipeline = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))

    build_steps = pipeline["jobs"]["build"]["steps"]
    build_step = next(s for s in build_steps if s.get("name") == "Build Workspace Packages")
    assert "Skipping" not in build_step["run"]
    assert "for package in packages/*;" not in build_step["run"]

    upload_steps = [
        s for s in build_steps if str(s.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    expected_upload_guards = {
        "dist-core": "contains(fromJSON(needs.plan.outputs.build_matrix), 'core')",
        "dist-workflows": "contains(fromJSON(needs.plan.outputs.build_matrix), 'plugins-workflows')",
        "dist-providers": "contains(fromJSON(needs.plan.outputs.build_matrix), 'providers-airflow')",
        "dist-sinks": "contains(fromJSON(needs.plan.outputs.build_matrix), 'plugins-sinks')",
        "dist-tui": "contains(fromJSON(needs.plan.outputs.build_matrix), 'plugins-tui')",
    }
    assert {s["with"]["name"]: s.get("if") for s in upload_steps} == expected_upload_guards

    # Verify Build Workspace Packages builds and verifies only BUILD_MATRIX entries.
    build_workspace = tmp_path / "build_ws"
    for pkg_name in ("core", "plugins-tui"):
        pkg_dir = build_workspace / "packages" / pkg_name
        pkg_dir.mkdir(parents=True)
        (pkg_dir / "pyproject.toml").write_text(
            f'[project]\nname = "{pkg_name}"\n', encoding="utf-8"
        )
    (build_workspace / "build-constraints.txt").write_text("hatchling==1.33.0\n", encoding="utf-8")
    stub_bin = tmp_path / "stub_bin"
    stub_bin.mkdir()
    built_log = tmp_path / "built.log"
    verify_log = tmp_path / "verify.log"

    stub_uv = stub_bin / "uv"
    stub_uv.write_text(
        f'#!/bin/sh\nmkdir -p dist\nprintf "%s\\n" "$(basename "$PWD")" >> "{built_log}"\n',
        encoding="utf-8",
    )
    stub_uv.chmod(0o755)

    stub_python = stub_bin / "python"
    stub_python.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$@" > "{verify_log}"\n',
        encoding="utf-8",
    )
    stub_python.chmod(0o755)

    build_res = subprocess.run(
        [shutil.which("bash"), "-euo", "pipefail", "-c", build_step["run"]],
        cwd=build_workspace,
        env={
            **os.environ,
            "PATH": f"{stub_bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "BUILD_MATRIX": '["plugins-tui"]',
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert build_res.returncode == 0
    assert built_log.read_text(encoding="utf-8").splitlines() == ["plugins-tui"]
    assert verify_log.read_text(encoding="utf-8").splitlines() == [
        "scripts/tighten_dependencies.py",
        "--verify-wheels",
        "packages/plugins-tui/dist",
    ]

    run_tests_step = next(
        s for s in pipeline["jobs"]["test-plugins"]["steps"] if s.get("name") == "Run Tests"
    )
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "ci_plan.py", scripts_dir / "ci_plan.py")
    shutil.copy2(ROOT / "scripts" / "run_package_tests.py", scripts_dir / "run_package_tests.py")

    for workflow_rel in (
        ".github/workflows/ci.yml",
        ".github/workflows/main-assurance.yml",
        ".github/workflows/release.yml",
    ):
        wf_text = (ROOT / workflow_rel).read_text(encoding="utf-8")
        assert "TEST_ARGS=" not in wf_text
        assert 'case "$PACKAGES" in' not in wf_text
    venv_bin = tmp_path / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    (dist_dir / "imednet-1.2.0-py3-none-any.whl").write_bytes(b"wheel")
    marker_file = tmp_path / "wheel_mode.txt"

    stub_pytest = venv_bin / "pytest"
    stub_pytest.write_text(
        f'#!/bin/sh\nprintf "%s" "${{IMEDNET_TEST_WHEELS:-unset}}" > "{marker_file}"\nexit 5\n',
        encoding="utf-8",
    )
    stub_pytest.chmod(0o755)

    res = subprocess.run(
        [shutil.which("bash"), "-e", "-c", run_tests_step["run"]],
        cwd=tmp_path,
        env={**os.environ, "PACKAGE": "core"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 5
    assert marker_file.read_text(encoding="utf-8") == "1"

    bad_pkg = subprocess.run(
        [shutil.which("bash"), "-e", "-c", run_tests_step["run"]],
        cwd=tmp_path,
        env={**os.environ, "PACKAGE": "nonexistent-pkg"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_pkg.returncode != 0


def _mutate_ruff_rev(project: dict, hooks: dict, typos_cfg: dict, pipeline: dict) -> None:
    hooks["repos"].append(
        {
            "repo": "https://github.com/astral-sh/ruff-pre-commit",
            "rev": "0" * 40,
            "hooks": [{"id": "ruff-check"}],
        }
    )


def _mutate_typos_rev(project: dict, hooks: dict, typos_cfg: dict, pipeline: dict) -> None:
    hooks["repos"].append(
        {
            "repo": "https://github.com/crate-ci/typos",
            "rev": "0" * 40,
            "hooks": [{"id": "typos"}],
        }
    )


def _mutate_unpinned_dev_typos(project: dict, hooks: dict, typos_cfg: dict, pipeline: dict) -> None:
    deps = project["dependency-groups"]["dev"]
    project["dependency-groups"]["dev"] = ["typos" if d.startswith("typos==") else d for d in deps]


def _mutate_legacy_ruff_hook_id(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    local_repo = next(repo for repo in hooks["repos"] if repo["repo"] == "local")
    ruff_hook = next(h for h in local_repo["hooks"] if h["id"] == "ruff-check")
    ruff_hook["id"] = "ruff"


def _mutate_up038_ignore(project: dict, hooks: dict, typos_cfg: dict, pipeline: dict) -> None:
    local_repo = next(repo for repo in hooks["repos"] if repo["repo"] == "local")
    ruff_hook = next(h for h in local_repo["hooks"] if h["id"] == "ruff-check")
    ruff_hook["args"].append("--ignore=UP038")


def _mutate_mutating_typos_hook(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    local_repo = next(repo for repo in hooks["repos"] if repo["repo"] == "local")
    typos_hook = next(h for h in local_repo["hooks"] if h["id"] == "typos")
    typos_hook["args"] = ["--write-changes"]


def _mutate_typos_diff_flag(project: dict, hooks: dict, typos_cfg: dict, pipeline: dict) -> None:
    project["tool"]["hatch"]["envs"]["lint"]["scripts"]["typos-check"] = "typos --diff {args:.}"


def _mutate_missing_soid(project: dict, hooks: dict, typos_cfg: dict, pipeline: dict) -> None:
    typos_cfg["default"]["extend-words"].pop("SOID", None)


def _mutate_missing_vas(project: dict, hooks: dict, typos_cfg: dict, pipeline: dict) -> None:
    typos_cfg["default"]["extend-words"].pop("VAS", None)


def _mutate_missing_tui_ignores(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["ruff"]["lint"]["per-file-ignores"].pop(
        "packages/plugins-tui/tests/**/*.py", None
    )


def _mutate_weakened_ruff_select(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["ruff"]["lint"]["select"].remove("SLF")


def _mutate_package_scoped_fmt(project: dict, hooks: dict, typos_cfg: dict, pipeline: dict) -> None:
    project["tool"]["hatch"]["envs"]["lint"]["scripts"]["fmt"] = (
        "ruff format --check {args:packages}"
    )


def _mutate_quality_all_packages_arg(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["quality"]["scripts"]["all"][0] = (
        "hatch run lint:all {args:packages}"
    )


def _mutate_widened_mypy_scope(project: dict, hooks: dict, typos_cfg: dict, pipeline: dict) -> None:
    project["tool"]["hatch"]["envs"]["lint"]["scripts"]["mypy-check"] = "mypy {args:.}"


def _mutate_narrowed_mypy_scope(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["lint"]["scripts"]["mypy-check"] = "mypy {args:packages}"


def _mutate_mypy_python_version_drift(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["mypy"]["python_version"] = "3.13"


def _mutate_mypy_strict_disabled(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["mypy"]["strict"] = False


def _mutate_mypy_warn_unused_ignores_disabled(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["mypy"]["warn_unused_ignores"] = False


def _mutate_mypy_warn_redundant_casts_disabled(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["mypy"]["warn_redundant_casts"] = False


def _mutate_global_mypy_path(project: dict, hooks: dict, typos_cfg: dict, pipeline: dict) -> None:
    project["tool"]["mypy"]["mypy_path"] = ["packages/core/src"]


def _mutate_reintroduced_global_lint(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    pipeline["jobs"]["global-lint"] = {"name": "Global Code Quality Check", "steps": []}


def _mutate_pre_commit_pip_install(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    pipeline["jobs"]["fast-checks"]["steps"].append({"run": "pip install ruff"})


def _mutate_pre_commit_unpinned_uvx(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    for step in pipeline["jobs"]["fast-checks"]["steps"]:
        if "run" in step and "pre-commit" in step["run"]:
            step["run"] = "uvx pre-commit run --all-files --show-diff-on-failure"


def _mutate_quality_waits_for_pre_commit(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    pipeline["jobs"]["quality"]["needs"] = ["fast-checks"]


def _mutate_quality_missing_run_quality_if(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    pipeline["jobs"]["quality"].pop("if", None)


def _mutate_duplicate_ruff_in_quality(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    pipeline["jobs"]["quality"]["steps"].append({"run": "uv run ruff check ."})


def _mutate_duplicate_typos_in_quality(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    pipeline["jobs"]["quality"]["steps"].append({"run": "uv run typos --force-exclude ."})


def _mutate_duplicate_secret_scan_in_quality(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    pipeline["jobs"]["quality"]["steps"].append(
        {"run": 'uvx --from "detect-secrets==1.5.0" python scripts/run_secret_scan.py .'}
    )


def _mutate_duplicate_pytest_in_quality(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    pipeline["jobs"]["quality"]["steps"].append({"run": "uv run pytest -q"})


def _mutate_build_waits_for_quality(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    pipeline["jobs"]["build"]["needs"] = ["plan", "quality"]


def _mutate_build_gated_on_test_matrix(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    pipeline["jobs"]["build"]["if"] = "needs.plan.outputs.matrix != '[]'"


def _mutate_consumption_gated_on_test_matrix(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    pipeline["jobs"]["validate-package-consumption"]["if"] = "needs.plan.outputs.matrix != '[]'"


def _mutate_fuzzing_missing_run_fuzzing_gate(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    pipeline["jobs"]["test-core"]["strategy"]["matrix"]["shard"] = [1]


def _mutate_test_missing_skipped_build_allowance(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    pipeline["jobs"]["test-plugins"]["if"] = "needs.plan.outputs.matrix != '[]'"


def _mutate_core_sinks_ignore_glob(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    run_step = next(
        s for s in pipeline["jobs"]["test-plugins"]["steps"] if s.get("name") == "Run Tests"
    )
    run_step["run"] = run_step["run"] + " --ignore-glob=*sinks*"


def _mutate_missing_ci_gate(project: dict, hooks: dict, typos_cfg: dict, pipeline: dict) -> None:
    pipeline["jobs"].pop("ci-gate", None)


def _mutate_ci_gate_bare_always(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    pipeline["jobs"]["ci-gate"]["if"] = "always()"


def _mutate_missing_sinks_export_filter(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    filter_step = next(s for s in pipeline["jobs"]["plan"]["steps"] if s.get("id") == "filter")
    filter_step["with"]["filters"] = filter_step["with"]["filters"].replace(
        "  - 'packages/plugins-sinks/**'\n", ""
    )


def _mutate_build_unconditional_upload(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    upload_step = next(
        s for s in pipeline["jobs"]["build"]["steps"] if s.get("name") == "Upload Core Artifact"
    )
    upload_step["if"] = "needs.plan.outputs.build_matrix != '[]'"


def _mutate_docs_missing_run_docs_if(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    pipeline["jobs"]["docs"].pop("if", None)


def _mutate_plan_missing_run_docs_output(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    pipeline["jobs"]["plan"]["outputs"].pop("run_docs", None)


def _mutate_test_hatch_run(project: dict, hooks: dict, typos_cfg: dict, pipeline: dict) -> None:
    run_step = next(
        s for s in pipeline["jobs"]["test-plugins"]["steps"] if s.get("name") == "Run Tests"
    )
    run_step["run"] = "hatch run test"


def _mutate_test_exit_code_5_bypass(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    run_step = next(
        s for s in pipeline["jobs"]["test-plugins"]["steps"] if s.get("name") == "Run Tests"
    )
    run_step["run"] += '\n|| { RET=$?; if [ $RET -eq 5 ]; then exit 0; fi; exit $RET; }'


def _mutate_detect_secrets_rev(project: dict, hooks: dict, typos_cfg: dict, pipeline: dict) -> None:
    secrets_repo = next(repo for repo in hooks["repos"] if "Yelp/detect-secrets" in repo["repo"])
    secrets_repo["rev"] = "v1.4.0"


def _mutate_unpinned_lint_pre_commit(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["dependency-groups"]["pre-commit"] = ["pre-commit"]


def _mutate_lint_pre_commit_version_drift(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["lint"]["scripts"]["secrets"] = (
        'uvx --from "pre-commit==4.6.0" pre-commit run detect-secrets --all-files'  # pragma: allowlist secret
    )


def _mutate_lint_secrets_raw_hook_directory(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["lint"]["scripts"]["secrets"] = (
        "detect-secrets-hook --baseline .secrets.baseline {args:.}"
    )


def _mutate_lint_secrets_legacy_script(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["lint"]["scripts"]["secrets"] = (
        "python scripts/run_secret_scan.py {args:.}"
    )


def _mutate_lint_all_missing_pre_commit(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["lint"]["scripts"]["all"] = (
        "uv run --locked --all-packages --all-extras python scripts/run_quality_gates.py"
    )


def _mutate_lint_python_pin(project: dict, hooks: dict, typos_cfg: dict, pipeline: dict) -> None:
    project["tool"]["hatch"]["envs"]["lint"]["python"] = "3.12"


def _mutate_lint_uv_no_config(project: dict, hooks: dict, typos_cfg: dict, pipeline: dict) -> None:
    project["tool"]["hatch"]["envs"]["lint"]["env-vars"] = {"UV_NO_CONFIG": "true"}


def _mutate_lint_pythonpath_override(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["lint"]["env-vars"]["PYTHONPATH"] = "packages/core/src"


def _mutate_lint_unlocked_dependencies(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["lint"]["dependencies"] = ["mypy==1.15.0"]


def _mutate_default_unlocked_dependencies(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["default"]["dependencies"] = [
        "imednet @ {root:uri}/packages/core"
    ]


def _mutate_unisolated_semgrep_check(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["lint"]["scripts"]["semgrep-check"] = (
        "semgrep scan --config p/security-audit --metrics off --error {args:packages scripts}"
    )


def _mutate_semgrep_version_drift(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["lint"]["scripts"]["semgrep-check"] = (
        "uvx semgrep scan --config p/security-audit --metrics off --error {args:packages scripts}"
    )


def _mutate_semgrep_excludes_scripts(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["lint"]["scripts"]["semgrep-check"] = (
        "uv run --locked --all-packages --all-extras "
        "python scripts/run_semgrep.py --config .github/semgrep/security-audit.yml {args:packages}"
    )


def _mutate_semgrep_remote_ruleset(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["lint"]["scripts"]["semgrep-check"] = (
        "uv run --locked --all-packages --all-extras "
        "python scripts/run_semgrep.py --config p/security-audit {args:packages scripts}"
    )


def _mutate_global_s101_ignore(project: dict, hooks: dict, typos_cfg: dict, pipeline: dict) -> None:
    project["tool"]["ruff"]["lint"]["ignore"].append("S101")


def _mutate_global_complexity_ignore(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["ruff"]["lint"]["ignore"].append("PLR0911")


def _mutate_global_e501_ignore(project: dict, hooks: dict, typos_cfg: dict, pipeline: dict) -> None:
    project["tool"]["ruff"]["lint"]["ignore"].append("E501")


def _mutate_global_dead_ruff_ignore(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["ruff"]["lint"]["ignore"].append("PLR0917")


def _mutate_package_wide_complexity_ignore(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["ruff"]["lint"]["per-file-ignores"]["packages/core/**/*.py"] = ["C901"]


def _mutate_file_wide_s608_ignore(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["ruff"]["lint"]["per-file-ignores"][
        "packages/core/src/imednet/integrations/parquet.py"
    ] = ["S608"]


def _mutate_package_wide_slf001_ignore(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["ruff"]["lint"]["per-file-ignores"]["packages/core/**/*.py"] = ["SLF001"]


def _mutate_blanket_scripts_s_ignore(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["ruff"]["lint"]["per-file-ignores"]["scripts/**/*.py"] = [
        "SLF001",
        "S",
        "D",
        "RUF",
        "RET",
    ]


def _mutate_unpinned_lint_pip_audit(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["dependency-groups"]["audit"] = ["pip-audit"]


def _mutate_ci_quality_duplicated_tool_pin(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    pipeline["jobs"]["quality"]["steps"].append(
        {"run": 'uvx --from "semgrep==1.190.0" semgrep scan packages'}
    )


def _mutate_lint_audit_ignore_vuln(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["lint"]["scripts"]["audit"] = (
        "uv run --locked --all-packages --all-extras python scripts/audit_dependencies.py --ignore-vuln CVE-2026-0001"
    )


def _mutate_lint_all_unlocked(project: dict, hooks: dict, typos_cfg: dict, pipeline: dict) -> None:
    project["tool"]["hatch"]["envs"]["lint"]["scripts"]["all"] = (
        "uv run --all-packages --all-extras python scripts/run_quality_gates.py --with-pre-commit"
    )


def _mutate_ci_quality_requirements_txt_audit(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    pipeline["jobs"]["quality"]["steps"].append(
        {
            "run": (
                "uv export --locked --format requirements-txt -o /tmp/reqs.txt\n"
                'uvx --from "pip-audit==2.10.1" pip-audit -r /tmp/reqs.txt'
            )
        }
    )


def _mutate_missing_verify_static_quality_runner(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["default"]["scripts"]["verify-static"] = (
        'uvx --from "pre-commit==4.7.0" pre-commit run --all-files'
    )


def _mutate_missing_verify_static_pre_commit(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["default"]["scripts"]["verify-static"] = (
        "uv run --locked --all-packages --all-extras python scripts/run_quality_gates.py"
    )


def _mutate_verify_tests_combined_pytest(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["default"]["scripts"]["verify-tests"] = (
        "pytest -q --cov=imednet --cov-fail-under=90"
    )


def _mutate_docs_missing_locked(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["default"]["scripts"]["docs"] = (
        "uv run --group docs python scripts/build_docs.py"
    )


def _mutate_root_sanitization_bare_python(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    local_repo = next(repo for repo in hooks["repos"] if repo["repo"] == "local")
    hook = next(h for h in local_repo["hooks"] if h["id"] == "check-root-sanitization")
    hook["entry"] = "python scripts/check_root_files.py"


def _mutate_hardcoded_hatch_test_path(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["default"]["scripts"]["test"] = (
        "uv run --locked --all-packages --all-extras --group docs pytest --ignore=tests/live/ {args:tests/}"
    )


def _mutate_missing_pre_commit_model_stubs_hook(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    local_repo = next(repo for repo in hooks["repos"] if repo["repo"] == "local")
    local_repo["hooks"] = [h for h in local_repo["hooks"] if h["id"] != "check-model-stubs"]


def _mutate_unscoped_pre_commit_model_stubs_hook(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    local_repo = next(repo for repo in hooks["repos"] if repo["repo"] == "local")
    hook = next(h for h in local_repo["hooks"] if h["id"] == "check-model-stubs")
    hook["files"] = r"^.*\.py$"


def _mutate_duplicate_stub_check_in_quality(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    pipeline["jobs"]["quality"]["steps"].append(
        {
            "run": (
                'uv run python -c "from imednet.models.engine import ModelEngine; '
                "ModelEngine.generate_stubs('packages/core/src/imednet/models')\"\n"
                "git diff --exit-code packages/core/src/imednet/models/"
            )
        }
    )


def _mutate_missing_quality_runner(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    for step in pipeline["jobs"]["quality"]["steps"]:
        if "run" in step and "run_quality_gates.py" in step["run"]:
            step["run"] = "echo skipped"


def _mutate_lint_shared_mypy_cache(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["lint"].setdefault("env-vars", {}).pop("MYPY_CACHE_DIR", None)


def _mutate_missing_job_timeout(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    pipeline["jobs"]["test-core"].pop("timeout-minutes", None)


def _mutate_zero_job_timeout(project: dict, hooks: dict, typos_cfg: dict, pipeline: dict) -> None:
    pipeline["jobs"]["fast-checks"]["timeout-minutes"] = 0


def _mutate_excessive_job_timeout(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    pipeline["jobs"]["test-core"]["timeout-minutes"] = 61


def _mutate_string_job_timeout(project: dict, hooks: dict, typos_cfg: dict, pipeline: dict) -> None:
    pipeline["jobs"]["plan"]["timeout-minutes"] = "5"


def _mutate_bool_job_timeout(project: dict, hooks: dict, typos_cfg: dict, pipeline: dict) -> None:
    pipeline["jobs"]["ci-gate"]["timeout-minutes"] = True


def _mutate_symilar_check_fail_under(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["lint"]["scripts"]["symilar-check"] = (
        'uvx --from "pylint==4.2.1" pylint --rcfile=pyproject.toml --disable=all --enable=duplicate-code --fail-under=9.0 {args:packages}'
    )


def _mutate_quality_all_reintroduces_duplication_check(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["quality"]["scripts"]["all"].append(
        "hatch run duplication:check {args:packages}"
    )


def _mutate_ci_quality_reintroduces_similarities(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    pipeline["jobs"]["quality"]["steps"].append(
        {
            "run": (
                'uvx --from "pylint==4.2.1" pylint --rcfile=pyproject.toml '
                "--disable=all --enable=similarities --min-similarity-lines=20 packages"
            )
        }
    )


def _mutate_pylint_version_drift(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["dependency-groups"]["pylint"] = ["pylint>=4.0"]


def _mutate_duplication_pylint_version_drift(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["duplication"]["dependencies"] = ["pylint==4.1.3"]


def _mutate_plan_all_changed_files(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    set_matrix_step = next(
        s for s in pipeline["jobs"]["plan"]["steps"] if s.get("id") == "set-matrix"
    )
    set_matrix_step["env"]["ALL_CHANGED_FILES"] = (
        "${{ steps.changed-files.outputs.all_changed_files }}"
    )


def _mutate_plan_missing_renamed_files(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    set_matrix_step = next(
        s for s in pipeline["jobs"]["plan"]["steps"] if s.get("id") == "set-matrix"
    )
    set_matrix_step["env"].pop("ALL_OLD_NEW_RENAMED_FILES", None)


def _mutate_missing_airflow_testpath(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    testpaths = project["tool"]["pytest"]["ini_options"]["testpaths"]
    project["tool"]["pytest"]["ini_options"]["testpaths"] = [
        p for p in testpaths if p != "packages/providers-airflow/tests"
    ]


def _mutate_missing_pytest_pythonpath(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["pytest"]["ini_options"].pop("pythonpath", None)


def _mutate_pytest_strict_markers_disabled(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["pytest"]["ini_options"]["strict_markers"] = False


def _mutate_pytest_strict_config_disabled(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["pytest"]["ini_options"]["strict_config"] = False


def _mutate_missing_pytest_asyncio_default_fixture_loop_scope(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["pytest"]["ini_options"].pop("asyncio_default_fixture_loop_scope", None)


def _mutate_reintroduced_blanket_warning_ignore(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["pytest"]["ini_options"]["filterwarnings"] = ["ignore::ResourceWarning"]


def _mutate_verify_tests_missing_docs_group(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["default"]["scripts"]["verify-tests"] = (
        "uv run --locked --all-packages --all-extras python scripts/run_package_tests.py --all"
    )


def _mutate_hatch_test_missing_docs_group(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["default"]["scripts"]["test"] = (
        "uv run --locked --all-packages --all-extras pytest --ignore=tests/live/ {args}"
    )


def _mutate_verify_pyodide_tutorials_missing_playwright_group(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["default"]["scripts"]["verify-pyodide-tutorials"] = (
        "uv run --locked --all-packages --all-extras python scripts/verify_pyodide_tutorials.py {args}"
    )


def _mutate_verify_pyodide_tutorials_underscore_missing_playwright_group(
    project: dict, hooks: dict, typos_cfg: dict, pipeline: dict
) -> None:
    project["tool"]["hatch"]["envs"]["default"]["scripts"]["verify_pyodide_tutorials"] = (
        "uv run --locked --all-packages --all-extras python scripts/verify_pyodide_tutorials.py {args}"
    )


@pytest.mark.parametrize(
    "mutator",
    [
        _mutate_ruff_rev,
        _mutate_typos_rev,
        _mutate_unpinned_dev_typos,
        _mutate_detect_secrets_rev,
        _mutate_unpinned_lint_pre_commit,
        _mutate_lint_pre_commit_version_drift,
        _mutate_lint_secrets_raw_hook_directory,
        _mutate_lint_secrets_legacy_script,
        _mutate_lint_all_missing_pre_commit,
        _mutate_lint_python_pin,
        _mutate_lint_uv_no_config,
        _mutate_lint_pythonpath_override,
        _mutate_lint_unlocked_dependencies,
        _mutate_default_unlocked_dependencies,
        _mutate_unisolated_semgrep_check,
        _mutate_semgrep_version_drift,
        _mutate_semgrep_excludes_scripts,
        _mutate_semgrep_remote_ruleset,
        _mutate_global_s101_ignore,
        _mutate_global_complexity_ignore,
        _mutate_global_e501_ignore,
        _mutate_global_dead_ruff_ignore,
        _mutate_file_wide_s608_ignore,
        _mutate_package_wide_slf001_ignore,
        _mutate_package_wide_complexity_ignore,
        _mutate_blanket_scripts_s_ignore,
        _mutate_unpinned_lint_pip_audit,
        _mutate_ci_quality_duplicated_tool_pin,
        _mutate_lint_audit_ignore_vuln,
        _mutate_lint_all_unlocked,
        _mutate_ci_quality_requirements_txt_audit,
        _mutate_missing_verify_static_quality_runner,
        _mutate_missing_verify_static_pre_commit,
        _mutate_verify_tests_combined_pytest,
        _mutate_docs_missing_locked,
        _mutate_root_sanitization_bare_python,
        _mutate_hardcoded_hatch_test_path,
        _mutate_missing_pre_commit_model_stubs_hook,
        _mutate_unscoped_pre_commit_model_stubs_hook,
        _mutate_duplicate_stub_check_in_quality,
        _mutate_missing_quality_runner,
        _mutate_legacy_ruff_hook_id,
        _mutate_up038_ignore,
        _mutate_mutating_typos_hook,
        _mutate_typos_diff_flag,
        _mutate_missing_soid,
        _mutate_missing_vas,
        _mutate_missing_tui_ignores,
        _mutate_weakened_ruff_select,
        _mutate_package_scoped_fmt,
        _mutate_quality_all_packages_arg,
        _mutate_widened_mypy_scope,
        _mutate_narrowed_mypy_scope,
        _mutate_mypy_python_version_drift,
        _mutate_mypy_strict_disabled,
        _mutate_mypy_warn_unused_ignores_disabled,
        _mutate_mypy_warn_redundant_casts_disabled,
        _mutate_global_mypy_path,
        _mutate_lint_shared_mypy_cache,
        _mutate_reintroduced_global_lint,
        _mutate_pre_commit_pip_install,
        _mutate_pre_commit_unpinned_uvx,
        _mutate_quality_waits_for_pre_commit,
        _mutate_quality_missing_run_quality_if,
        _mutate_duplicate_ruff_in_quality,
        _mutate_duplicate_typos_in_quality,
        _mutate_duplicate_secret_scan_in_quality,
        _mutate_duplicate_pytest_in_quality,
        _mutate_build_waits_for_quality,
        _mutate_build_gated_on_test_matrix,
        _mutate_consumption_gated_on_test_matrix,
        _mutate_fuzzing_missing_run_fuzzing_gate,
        _mutate_test_missing_skipped_build_allowance,
        _mutate_core_sinks_ignore_glob,
        _mutate_missing_ci_gate,
        _mutate_ci_gate_bare_always,
        _mutate_missing_sinks_export_filter,
        _mutate_build_unconditional_upload,
        _mutate_docs_missing_run_docs_if,
        _mutate_plan_missing_run_docs_output,
        _mutate_test_hatch_run,
        _mutate_test_exit_code_5_bypass,
        _mutate_missing_job_timeout,
        _mutate_zero_job_timeout,
        _mutate_excessive_job_timeout,
        _mutate_string_job_timeout,
        _mutate_bool_job_timeout,
        _mutate_symilar_check_fail_under,
        _mutate_quality_all_reintroduces_duplication_check,
        _mutate_ci_quality_reintroduces_similarities,
        _mutate_pylint_version_drift,
        _mutate_duplication_pylint_version_drift,
        _mutate_plan_all_changed_files,
        _mutate_plan_missing_renamed_files,
        _mutate_missing_airflow_testpath,
        _mutate_missing_pytest_pythonpath,
        _mutate_pytest_strict_markers_disabled,
        _mutate_pytest_strict_config_disabled,
        _mutate_missing_pytest_asyncio_default_fixture_loop_scope,
        _mutate_reintroduced_blanket_warning_ignore,
        _mutate_verify_tests_missing_docs_group,
        _mutate_hatch_test_missing_docs_group,
        _mutate_verify_pyodide_tutorials_missing_playwright_group,
        _mutate_verify_pyodide_tutorials_underscore_missing_playwright_group,
    ],
)
def test_guardrail_manifest_contract_rejects_simulated_drift(mutator) -> None:
    project, hooks, typos_cfg, pipeline = (copy.deepcopy(m) for m in _load_guardrail_manifests())
    mutator(project, hooks, typos_cfg, pipeline)
    with pytest.raises(AssertionError):
        _assert_guardrail_contract(project, hooks, typos_cfg, pipeline)


def test_verification_docs_specify_workspace_quality_all() -> None:
    checked_paths = [
        ROOT / "AGENTS.md",
        ROOT / "docs/how-to/verification.rst",
    ]
    for path in checked_paths:
        text = path.read_text(encoding="utf-8")
        assert "uvx hatch run quality:all" in text, f"Missing workspace quality:all in {path}"
        assert "quality:all packages" not in text, f"Stale package-scoped quality:all in {path}"


def _extract_markdown_bullet(text: str, heading: str) -> str:
    prefix = f"- **{heading}:**"
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(prefix):
            return stripped
    raise AssertionError(f"Missing markdown bullet {prefix!r}")


def _extract_mypy_targets(project: dict) -> list[str]:
    mypy_script = str(project["tool"]["hatch"]["envs"]["lint"]["scripts"]["mypy-check"])
    match = re.search(r"\{args:([^}]+)\}", mypy_script)
    assert match is not None, f"Could not parse mypy-check targets from {mypy_script!r}"
    return [token for token in match.group(1).split() if token]


def _extract_quality_gate_tokens(
    commands: list[tuple[str, list[str]]],
) -> list[tuple[str, tuple[str, ...]]]:
    gate_tokens: list[tuple[str, tuple[str, ...]]] = []
    for label, argv in commands:
        script_tokens = [arg for arg in argv if arg.startswith("scripts/") and arg.endswith(".py")]
        if script_tokens:
            gate_tokens.append((label, (script_tokens[0],)))
            continue
        if argv[:2] == ["uvx", "--from"] and len(argv) >= 4:
            gate_tokens.append((label, (argv[3],)))
            continue
        if argv[:2] == ["uv", "run"] and "--only-group" in argv:
            group_idx = argv.index("--only-group")
            if group_idx + 2 < len(argv):
                gate_tokens.append((label, (argv[group_idx + 2],)))
                continue
        if "-m" in argv:
            mod_idx = argv.index("-m")
            module_name = argv[mod_idx + 1]
            flags = tuple(arg for arg in argv[mod_idx + 2 :] if arg.startswith("--"))
            gate_tokens.append((label, (module_name, *flags)))
            continue
        gate_tokens.append((label, (label,)))
    return gate_tokens


def _assert_verification_guides_parity(
    agents_text: str,
    verification_rst_text: str,
    project: dict,
    hooks: dict,
    pipeline: dict,
    quality_gate_commands: list[tuple[str, list[str]]],
) -> None:
    pinned_pre_commit_cmd = (
        "uv run --locked --inexact --only-group pre-commit pre-commit run --all-files"
    )

    for doc_name, text in (
        ("AGENTS.md", agents_text),
        ("docs/how-to/verification.rst", verification_rst_text),
    ):
        assert pinned_pre_commit_cmd in text, (
            f"{doc_name} must specify locked pre-commit command {pinned_pre_commit_cmd!r}"
        )
        assert re.search(r"\buvx\s+pre-commit\b", text) is None, (
            f"{doc_name} must not specify unpinned 'uvx pre-commit'"
        )

    hook_ids = {
        hook["id"]
        for repo in hooks.get("repos", [])
        for hook in repo.get("hooks", [])
        if isinstance(hook, dict) and "id" in hook
    }

    pre_commit_bullet = _extract_markdown_bullet(agents_text, "Pre-commit")
    fast_hygiene_bullet = _extract_markdown_bullet(agents_text, "Fast Hygiene Checks")
    strict_typing_bullet = _extract_markdown_bullet(agents_text, "Strict Typing")
    ci_graph_bullet = _extract_markdown_bullet(agents_text, "CI Pipeline Graph")
    documentation_bullet = _extract_markdown_bullet(agents_text, "Documentation")
    quality_bullet = _extract_markdown_bullet(agents_text, "Quality & Security Audits")

    required_playwright_tokens = (
        "hatch run verify-pyodide-tutorials",
        "uv run --locked --inexact --only-group playwright playwright install chromium",
        "IMEDNET_REQUIRE_PLAYWRIGHT=1",
        "IMEDNET_BUILT_HTML_DIR=docs/_build/html",
        "uv run --locked --inexact --group playwright pytest",
    )
    for doc_name, text in (
        ("AGENTS.md Documentation bullet", documentation_bullet),
        ("docs/how-to/verification.rst", verification_rst_text),
    ):
        for token in required_playwright_tokens:
            assert token in text, f"{doc_name} must document locked Playwright token {token!r}"

    fast_checks_match = re.search(
        r"``fast-checks``\s+executes\s+``pre-commit``\s*\(([^)]+)\)",
        verification_rst_text,
        re.DOTALL,
    )
    assert fast_checks_match is not None, (
        "docs/how-to/verification.rst must document the fast-checks pre-commit hook list"
    )
    fast_checks_hooks_text = fast_checks_match.group(1)

    if "zizmor" in hook_ids:
        assert "zizmor" in pre_commit_bullet, (
            "AGENTS.md Pre-commit bullet must document the local zizmor hook"
        )
        assert "zizmor" in fast_checks_hooks_text, (
            "docs/how-to/verification.rst fast-checks pre-commit hook list must document zizmor"
        )

    assert "scripts/run_fast_hygiene_checks.py" in fast_hygiene_bullet, (
        "AGENTS.md Fast Hygiene Checks bullet must reference scripts/run_fast_hygiene_checks.py"
    )
    assert "scripts/run_fast_hygiene_checks.py" in verification_rst_text, (
        "docs/how-to/verification.rst must reference scripts/run_fast_hygiene_checks.py"
    )

    quality_job_match = re.search(
        r"after\s+``plan``,\s+``quality``\s*\(([^)]+)\)",
        verification_rst_text,
        re.DOTALL,
    )
    assert quality_job_match is not None, (
        "docs/how-to/verification.rst must document the CI quality job gates"
    )
    quality_job_text = quality_job_match.group(1)

    for label, tokens in _extract_quality_gate_tokens(quality_gate_commands):
        for token in tokens:
            assert token in quality_bullet, (
                f"AGENTS.md Quality & Security Audits bullet missing gate {label!r} token {token!r}"
            )
            assert token in verification_rst_text, (
                f"docs/how-to/verification.rst missing gate {label!r} token {token!r}"
            )
            assert token in quality_job_text, (
                f"docs/how-to/verification.rst CI quality job summary missing gate {label!r} token {token!r}"
            )

    mypy_targets = _extract_mypy_targets(project)
    for target in mypy_targets:
        assert target in strict_typing_bullet, (
            f"AGENTS.md Strict Typing bullet missing mypy target {target!r}"
        )
    assert re.search(r"\b\d+\s+CI-checked\s+files\b", strict_typing_bullet) is None, (
        "AGENTS.md Strict Typing bullet must not hardcode a mypy file count"
    )
    assert re.search(r"\ball\s+\d+\b", strict_typing_bullet) is None, (
        "AGENTS.md Strict Typing bullet must not hardcode a file count"
    )

    ci_jobs = pipeline["jobs"]
    ci_gate_needs = ci_jobs["ci-gate"]["needs"]
    for job_id in (*ci_gate_needs, "ci-gate"):
        assert f"`{job_id}`" in ci_graph_bullet, (
            f"AGENTS.md CI Pipeline Graph bullet missing CI job `{job_id}`"
        )
    if "fuzzing" not in ci_jobs:
        assert "`fuzzing`" not in ci_graph_bullet, (
            "AGENTS.md CI Pipeline Graph bullet must not list obsolete standalone `fuzzing` job"
        )
    assert "scripts/install_and_verify_wheels.py" in ci_graph_bullet, (
        "AGENTS.md CI Pipeline Graph bullet must reference scripts/install_and_verify_wheels.py"
    )
    assert "source-mode" in ci_graph_bullet or "source mode" in ci_graph_bullet, (
        "AGENTS.md CI Pipeline Graph bullet must distinguish editable source mode"
    )
    assert "wheel mode" in ci_graph_bullet or "wheel-mode" in ci_graph_bullet, (
        "AGENTS.md CI Pipeline Graph bullet must distinguish wheel mode"
    )


def test_verification_guides_match_ci_and_quality_manifests() -> None:
    from scripts.run_quality_gates import build_commands, load_tool_pins

    project, hooks, _typos_cfg, pipeline = _load_guardrail_manifests()
    pins = load_tool_pins(ROOT / "pyproject.toml")
    quality_gate_commands = build_commands(pins, with_pre_commit=False)
    agents_text = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    verification_rst_text = (ROOT / "docs/how-to/verification.rst").read_text(encoding="utf-8")

    _assert_verification_guides_parity(
        agents_text,
        verification_rst_text,
        project,
        hooks,
        pipeline,
        quality_gate_commands,
    )


def _mutate_agents_unpinned_pre_commit(
    agents_text: str, verification_rst_text: str
) -> tuple[str, str]:
    return (
        agents_text.replace(
            "uv run --locked --inexact --only-group pre-commit pre-commit run --all-files",
            "uvx pre-commit run --all-files",
        ),
        verification_rst_text,
    )


def _mutate_verification_rst_unpinned_pre_commit(
    agents_text: str, verification_rst_text: str
) -> tuple[str, str]:
    return (
        agents_text,
        verification_rst_text.replace(
            "uv run --locked --inexact --only-group pre-commit pre-commit run --all-files",
            "uvx pre-commit run --all-files",
        ),
    )


def _mutate_agents_missing_zizmor_pre_commit_hook(
    agents_text: str, verification_rst_text: str
) -> tuple[str, str]:
    lines = [
        line.replace("zizmor", "action-check")
        if line.strip().startswith("- **Pre-commit:**")
        else line
        for line in agents_text.splitlines()
    ]
    return "\n".join(lines), verification_rst_text


def _mutate_verification_rst_missing_zizmor_pre_commit_hook(
    agents_text: str, verification_rst_text: str
) -> tuple[str, str]:
    mutated = re.sub(
        r"(``fast-checks``\s+executes\s+``pre-commit``\s*\([^)]*)zizmor([^)]*\))",
        r"\1action-check\2",
        verification_rst_text,
        flags=re.DOTALL,
    )
    return agents_text, mutated


def _mutate_agents_missing_ruff_baseline_gate(
    agents_text: str, verification_rst_text: str
) -> tuple[str, str]:
    return agents_text.replace("scripts/check_ruff_baseline.py", "ruff"), verification_rst_text


def _mutate_verification_rst_missing_zizmor_quality_gate(
    agents_text: str, verification_rst_text: str
) -> tuple[str, str]:
    mutated = re.sub(
        r"(after\s+``plan``,\s+``quality``\s*\([^)]*)zizmor([^)]*\))",
        r"\1workflow-audit\2",
        verification_rst_text,
        flags=re.DOTALL,
    )
    return agents_text, mutated


def _mutate_agents_missing_vulture_gate(
    agents_text: str, verification_rst_text: str
) -> tuple[str, str]:
    return agents_text.replace("vulture", "dead-code"), verification_rst_text


def _mutate_agents_hardcoded_mypy_count(
    agents_text: str, verification_rst_text: str
) -> tuple[str, str]:
    lines = [
        f"{line} (all 299 CI-checked files)"
        if line.strip().startswith("- **Strict Typing:**")
        else line
        for line in agents_text.splitlines()
    ]
    return "\n".join(lines), verification_rst_text


def _mutate_agents_missing_mypy_target(
    agents_text: str, verification_rst_text: str
) -> tuple[str, str]:
    lines = [
        line.replace("tests/typing/endpoint_contracts.py", "tests/typing/")
        if line.strip().startswith("- **Strict Typing:**")
        else line
        for line in agents_text.splitlines()
    ]
    return "\n".join(lines), verification_rst_text


def _mutate_agents_missing_ci_job(agents_text: str, verification_rst_text: str) -> tuple[str, str]:
    return agents_text.replace("`workspace-contracts`", "workspace checks"), verification_rst_text


def _mutate_agents_reintroduced_standalone_fuzzing_job(
    agents_text: str, verification_rst_text: str
) -> tuple[str, str]:
    lines = [
        f"{line} `fuzzing`" if line.strip().startswith("- **CI Pipeline Graph:**") else line
        for line in agents_text.splitlines()
    ]
    return "\n".join(lines), verification_rst_text


def _mutate_agents_missing_wheel_verifier_script(
    agents_text: str, verification_rst_text: str
) -> tuple[str, str]:
    return (
        agents_text.replace("scripts/install_and_verify_wheels.py", "IMEDNET_TEST_WHEELS=1"),
        verification_rst_text,
    )


def _mutate_agents_missing_playwright_commands(
    agents_text: str, verification_rst_text: str
) -> tuple[str, str]:
    lines = [
        "- **Documentation:** `hatch run docs` (local docs builds require Python 3.13 or newer)."
        if line.strip().startswith("- **Documentation:**")
        else line
        for line in agents_text.splitlines()
    ]
    return "\n".join(lines), verification_rst_text


def _mutate_verification_rst_missing_playwright_commands(
    agents_text: str, verification_rst_text: str
) -> tuple[str, str]:
    return (
        agents_text,
        verification_rst_text.replace(
            "uv run --locked --inexact --only-group playwright playwright install chromium",
            "playwright install chromium",
        ),
    )


@pytest.mark.parametrize(
    "mutator",
    [
        _mutate_agents_unpinned_pre_commit,
        _mutate_verification_rst_unpinned_pre_commit,
        _mutate_agents_missing_zizmor_pre_commit_hook,
        _mutate_verification_rst_missing_zizmor_pre_commit_hook,
        _mutate_agents_missing_ruff_baseline_gate,
        _mutate_verification_rst_missing_zizmor_quality_gate,
        _mutate_agents_missing_vulture_gate,
        _mutate_agents_hardcoded_mypy_count,
        _mutate_agents_missing_mypy_target,
        _mutate_agents_missing_ci_job,
        _mutate_agents_reintroduced_standalone_fuzzing_job,
        _mutate_agents_missing_wheel_verifier_script,
        _mutate_agents_missing_playwright_commands,
        _mutate_verification_rst_missing_playwright_commands,
    ],
)
def test_verification_guides_parity_rejects_simulated_drift(mutator) -> None:
    from scripts.run_quality_gates import build_commands, load_tool_pins

    project, hooks, _typos_cfg, pipeline = _load_guardrail_manifests()
    pins = load_tool_pins(ROOT / "pyproject.toml")
    quality_gate_commands = build_commands(pins, with_pre_commit=False)
    agents_text = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    verification_rst_text = (ROOT / "docs/how-to/verification.rst").read_text(encoding="utf-8")

    mutated_agents, mutated_verification = mutator(agents_text, verification_rst_text)
    with pytest.raises(AssertionError):
        _assert_verification_guides_parity(
            mutated_agents,
            mutated_verification,
            project,
            hooks,
            pipeline,
            quality_gate_commands,
        )


def _assert_workflow_security_and_timeouts(wf_name: str, wf: dict) -> None:
    sha_action_re = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}$")

    assert "concurrency" in wf, f"{wf_name} missing workflow concurrency"
    assert "group" in wf["concurrency"], f"{wf_name} missing concurrency.group"
    cancel_cfg = wf["concurrency"].get("cancel-in-progress")
    assert isinstance(cancel_cfg, bool) or cancel_cfg in {
        "${{ github.event_name == 'pull_request' }}",
        "${{ github.event_name == 'push' }}",
    }, f"{wf_name} invalid concurrency.cancel-in-progress: {cancel_cfg!r}"

    assert "permissions" in wf, f"{wf_name} missing top-level permissions"
    assert wf["permissions"] == {}, (
        f"{wf_name} unexpected top-level permissions: {wf['permissions']}"
    )

    triggers = wf.get("on") or wf.get(True) or {}

    for job_id, job in wf["jobs"].items():
        ctx = f"{wf_name}:{job_id}"
        assert isinstance(job.get("name"), str) and job["name"].strip(), (
            f"{ctx} missing explicit job name"
        )
        assert isinstance(job.get("permissions"), dict), f"{ctx} missing job permissions"
        if "uses" in job:
            uses = str(job["uses"])
            assert uses.startswith("./.github/workflows/") or sha_action_re.match(uses), (
                f"{ctx} reusable workflow must be local or SHA-pinned: {uses}"
            )
            assert "timeout-minutes" not in job, (
                f"{ctx} reusable workflow caller job must not set timeout-minutes"
            )
            if uses.startswith("./.github/workflows/"):
                assert (ROOT / uses.removeprefix("./")).is_file(), (
                    f"{ctx} references missing local workflow: {uses}"
                )
        else:
            _assert_job_timeout_minutes(ctx, job, min_minutes=1, max_minutes=60)
        if wf_name == "main-assurance.yml" and job_id == "scorecard":
            assert "pull_request" not in triggers
        job_if = " ".join(str(job.get("if", "")).split())
        if "always()" in job_if:
            assert "!cancelled()" in job_if, (
                f"{ctx} uses job-level always() without !cancelled(), "
                "which overrides concurrency cancel-in-progress"
            )

        steps = job.get("steps", [])
        for step_idx, step in enumerate(steps):
            step_label = f"{ctx}:{step.get('name', step.get('uses', 'unnamed'))}"
            if "uses" in step:
                uses = str(step["uses"])
                if uses.startswith("./.github/actions/"):
                    local_action = ROOT / uses.removeprefix("./") / "action.yml"
                    assert local_action.is_file(), (
                        f"{step_label} references missing local composite action: {uses}"
                    )
                    assert any(
                        str(prev.get("uses", "")).startswith("actions/checkout@")
                        for prev in steps[:step_idx]
                    ), f"{step_label} must execute actions/checkout before calling {uses}"
                    continue
                assert sha_action_re.match(uses), f"{step_label} not SHA-pinned: {uses}"
                if uses.startswith(("github/codeql-action/init@", "github/codeql-action/analyze@")):
                    assert wf_name == "codeql.yml", (
                        f"{step_label} invokes {uses} outside codeql.yml; keep CodeQL "
                        "Advanced Setup centralized in .github/workflows/codeql.yml"
                    )
                assert not uses.startswith("actions/cache@"), (
                    f"{step_label} uses combined actions/cache instead of explicit restore/save"
                )
                if uses.startswith("actions/checkout@"):
                    assert step.get("with", {}).get("persist-credentials") is False, (
                        f"{step_label} must set persist-credentials: false"
                    )
                if uses.startswith(("actions/cache/restore@", "actions/cache/save@")):
                    cache_path = str(step.get("with", {}).get("path", "")).strip()
                    assert ".venv" not in cache_path, (
                        f"{step_label} must not archive .venv in cache path: {cache_path!r}"
                    )
                    if cache_path == "~/.cache/uvx-tools":
                        key = str(step["with"]["key"])
                        assert '"' not in key, f"{step_label} cache key contains quotes: {key}"
                        assert key.startswith("uvx-tools-v2-${{ runner.os }}-py"), (
                            f"{step_label} unexpected uvx-tools cache key prefix: {key}"
                        )
                        assert key.endswith(
                            "-${{ hashFiles('pyproject.toml', 'uv.lock', '.github/requirements/semgrep-requirements.txt') }}"
                        ), f"{step_label} unexpected uvx-tools cache key suffix: {key}"
                        if uses.startswith("actions/cache/save@"):
                            assert step_idx > 0, f"{step_label} must be preceded by uv cache prune"
                            prev_step = steps[step_idx - 1]
                            prev_run = str(prev_step.get("run", ""))
                            assert "uv cache prune" in prev_run, (
                                f"{step_label} must run uv cache prune immediately before save"
                            )
                            assert not re.search(r"\buv\s+cache\s+prune\b[^\n]*--ci\b", prev_run), (
                                f"{step_label} must not pass --ci to uv cache prune"
                            )
                            assert prev_step.get("if") == step.get("if"), (
                                f"{step_label} prune step must share the same if guard as save"
                            )
                    elif "~/.cache/uv" in cache_path:
                        assert cache_path == "~/.cache/uv", (
                            f"{step_label} must cache only ~/.cache/uv: {cache_path!r}"
                        )
                        key = str(step["with"]["key"])
                        assert '"' not in key, f"{step_label} cache key contains quotes: {key}"
                        assert key.startswith("uv-cache-v2-${{ runner.os }}-py"), (
                            f"{step_label} unexpected uv cache key prefix: {key}"
                        )
                        assert key.endswith("-${{ hashFiles('uv.lock') }}"), (
                            f"{step_label} unexpected uv cache key suffix: {key}"
                        )
                        if uses.startswith("actions/cache/save@"):
                            assert step_idx > 0, f"{step_label} must be preceded by uv cache prune"
                            prev_step = steps[step_idx - 1]
                            prev_run = str(prev_step.get("run", ""))
                            assert "uv cache prune" in prev_run, (
                                f"{step_label} must run uv cache prune immediately before save"
                            )
                            assert not re.search(r"\buv\s+cache\s+prune\b[^\n]*--ci\b", prev_run), (
                                f"{step_label} must not pass --ci to uv cache prune"
                            )
                            assert prev_step.get("if") == step.get("if"), (
                                f"{step_label} prune step must share the same if guard as save"
                            )
                if uses.startswith("actions/upload-artifact@"):
                    cond = " ".join(str(step.get("if", "")).split())
                    if_no_files_found = str(
                        step.get("with", {}).get("if-no-files-found", "")
                    ).strip()
                    if "always()" in cond and if_no_files_found == "error":
                        prior_step_ids = {
                            s.get("id")
                            for s in steps[:step_idx]
                            if isinstance(s.get("id"), str) and s.get("id")
                        }
                        outcome_ids = set(re.findall(r"steps\.([A-Za-z0-9_-]+)\.outcome\b", cond))
                        has_outcome_guard = (
                            "!cancelled()" in cond
                            and bool(outcome_ids)
                            and outcome_ids.issubset(prior_step_ids)
                        )
                        has_hashfiles_guard = bool(
                            re.search(r"hashFiles\([^)]+\)\s*!=\s*(?:''|\"\")", cond)
                        )
                        assert has_outcome_guard or has_hashfiles_guard, (
                            f"{step_label} combines always() with if-no-files-found: error "
                            "without guarding on !cancelled() + prior steps.<id>.outcome or "
                            "hashFiles(...) != ''"
                        )
                if uses.startswith("actions/cache/save@"):
                    cond = str(step.get("if", ""))
                    if wf_name == "main-assurance.yml" and job_id == "deep-fuzzing":
                        assert "pull_request" not in triggers, (
                            f"{step_label} workflow must not run on pull_request"
                        )
                    else:
                        assert (
                            "github.event_name == 'push'" in cond
                            and "github.ref == 'refs/heads/main'" in cond
                        ), f"{step_label} must restrict cache saves to push on refs/heads/main"

            if "run" in step:
                script = str(step["run"])
                assert "${{" not in script, (
                    f"{step_label} contains unsafe template interpolation in run script"
                )
                assert not re.search(r"(?<!uv )pip install", script), (
                    f"{step_label} uses unpinned pip install instead of uv/uvx"
                )
                assert not re.search(r"\buv\s+cache\s+prune\b[^\n]*--ci\b", script), (
                    f"{step_label} must not pass --ci to uv cache prune"
                )
                if "GITHUB_PATH" in script:
                    assert '"$GITHUB_PATH"' in script, f"{step_label} must quote $GITHUB_PATH"


def test_semantic_pr_title_workflow_contract() -> None:
    wf_path = ROOT / ".github/workflows/semantic-pr-title.yml"
    assert wf_path.is_file()
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    _assert_workflow_security_and_timeouts("semantic-pr-title.yml", wf)

    triggers = _workflow_triggers(wf)
    assert set(triggers) == {"pull_request"}
    assert "pull_request_target" not in triggers
    assert triggers["pull_request"].get("types") == [
        "opened",
        "edited",
        "synchronize",
        "reopened",
        "closed",
    ]
    assert wf["concurrency"]["cancel-in-progress"] is True
    assert "github.event.pull_request.number" in wf["concurrency"]["group"]
    assert wf["permissions"] == {}

    jobs = wf["jobs"]
    assert list(jobs) == ["semantic-pr-title"]
    job = jobs["semantic-pr-title"]
    assert job["name"] == "Semantic PR Title"
    assert " ".join(str(job.get("if", "")).split()) == (
        "(github.event_name != 'pull_request' || github.event.action != 'closed')"
        " && !contains(github.event.pull_request.user.login, '[bot]')"
    )
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] == 5
    assert job["permissions"] == {"pull-requests": "read"}

    steps = job["steps"]
    assert len(steps) == 1
    step = steps[0]
    assert "if" not in step
    assert (
        step["uses"]
        == "amannn/action-semantic-pull-request@66e72920af32222769c386d81f89656ebcb6d6d5"
    )
    assert step["env"] == {"GITHUB_TOKEN": "${{ secrets.GITHUB_TOKEN }}"}
    configured_types = [
        line.strip() for line in str(step["with"]["types"]).splitlines() if line.strip()
    ]
    assert configured_types == [
        "feat",
        "fix",
        "chore",
        "docs",
        "ci",
        "test",
        "refactor",
        "perf",
        "revert",
    ]


def test_canonical_required_status_checks_match_workflows_and_contributing() -> None:
    import json

    config_path = ROOT / ".github/required-status-checks.json"
    assert config_path.is_file()
    config = json.loads(config_path.read_text(encoding="utf-8"))

    assert config["branch"] == "main"
    assert config["ruleset_id"] == 5921443
    assert config["ruleset_name"] == "Protect main"

    declared_checks = config["required_status_checks"]
    assert isinstance(declared_checks, list)
    declared_contexts = [entry["context"] for entry in declared_checks]
    assert declared_contexts == [
        "Workspace Quality & Security",
        "Semantic PR Title",
        "Plan CI Execution",
        "Build Distribution",
        "Hermetic Integration Sandbox",
        "Validate Package Consumption",
        "Build Documentation",
    ]

    for entry in declared_checks:
        workflow_rel = entry["workflow"]
        job_id = entry["job_id"]
        context = entry["context"]
        workflow_path = ROOT / workflow_rel
        assert workflow_path.is_file(), f"Missing workflow declared for {context!r}: {workflow_rel}"
        wf = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        jobs = wf.get("jobs", {})
        assert job_id in jobs, f"Job {job_id!r} missing in {workflow_rel}"
        assert jobs[job_id].get("name") == context, (
            f"Required status check {context!r} diverged from "
            f"{workflow_rel} jobs.{job_id}.name={jobs[job_id].get('name')!r}"
        )

    assert {
        (entry["workflow"], entry["job_id"], entry["context"]) for entry in declared_checks
    } == {
        (".github/workflows/ci.yml", "quality", "Workspace Quality & Security"),
        (".github/workflows/semantic-pr-title.yml", "semantic-pr-title", "Semantic PR Title"),
        (".github/workflows/ci.yml", "plan", "Plan CI Execution"),
        (".github/workflows/ci.yml", "build", "Build Distribution"),
        (".github/workflows/ci.yml", "integration-sandbox", "Hermetic Integration Sandbox"),
        (
            ".github/workflows/ci.yml",
            "validate-package-consumption",
            "Validate Package Consumption",
        ),
        (".github/workflows/ci.yml", "docs", "Build Documentation"),
    }

    contributing = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    for context in declared_contexts:
        assert f"`{context}`" in contributing
    assert ".github/required-status-checks.json" in contributing
    assert "scripts/verify_branch_protection.py" in contributing


def test_branch_protection_drift_workflow_is_read_only_and_scheduled() -> None:
    wf_path = ROOT / ".github/workflows/branch-protection-drift.yml"
    assert wf_path.is_file()
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))

    triggers = wf.get("on", wf.get(True, {}))
    assert "schedule" in triggers
    assert "workflow_dispatch" in triggers
    assert "pull_request" not in triggers
    assert "pull_request_target" not in triggers
    assert wf["permissions"] == {}
    assert wf["concurrency"]["cancel-in-progress"] is False

    jobs = wf["jobs"]
    assert list(jobs) == ["verify-branch-protection"]
    job = jobs["verify-branch-protection"]
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] == 5
    assert job["permissions"] == {"contents": "read"}
    assert "administration" not in job["permissions"]

    steps = job["steps"]
    verify_step = next(
        s for s in steps if "scripts/verify_branch_protection.py" in str(s.get("run", ""))
    )
    run_tokens = shlex.split(str(verify_step["run"]), comments=True)
    script_index = run_tokens.index("scripts/verify_branch_protection.py")
    assert "--exact" in run_tokens[script_index + 1 :]
    assert verify_step["env"]["GITHUB_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"
    assert verify_step["env"]["GITHUB_REPOSITORY"] == "${{ github.repository }}"


def test_dependency_audit_workflow_and_main_assurance_schedule_split() -> None:
    wf_path = ROOT / ".github/workflows/dependency-audit.yml"
    assert wf_path.is_file()
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    _assert_workflow_security_and_timeouts("dependency-audit.yml", wf)

    triggers = _workflow_triggers(wf)
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert "pull_request" not in triggers
    assert "pull_request_target" not in triggers
    assert wf["permissions"] == {}
    assert wf["concurrency"]["cancel-in-progress"] is False

    jobs = wf["jobs"]
    assert list(jobs) == ["audit-dependencies"]
    job = jobs["audit-dependencies"]
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] == 10
    assert job["permissions"] == {"contents": "read"}

    steps = job["steps"]
    setup_step = next(s for s in steps if s.get("uses") == SETUP_WORKSPACE_USES)
    assert setup_step.get("with", {}).get("python-version") == "3.12"
    audit_step = next(s for s in steps if "scripts/audit_dependencies.py" in str(s.get("run", "")))
    audit_run = str(audit_step["run"])
    assert "--ignore-vuln" not in audit_run
    assert "UV_NO_CONFIG" not in audit_run
    assert "requirements-txt" not in audit_run

    assurance_wf = yaml.safe_load(
        (ROOT / ".github/workflows/main-assurance.yml").read_text(encoding="utf-8")
    )
    quality_step = next(
        s
        for s in assurance_wf["jobs"]["quality"]["steps"]
        if s.get("name") == "Run Workspace Quality & Security Gates"
    )
    assert quality_step.get("env", {}).get("EVENT_NAME") == "${{ github.event_name }}"
    quality_run = str(quality_step["run"])
    assert 'if [ "$EVENT_NAME" = "schedule" ]; then' in quality_run
    assert "python scripts/run_quality_gates.py --skip-dependency-audit" in quality_run
    assert "\n  python scripts/run_quality_gates.py\n" in quality_run

    ci_wf = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    ci_quality_runs = "\n".join(
        str(s.get("run", "")) for s in ci_wf["jobs"]["quality"]["steps"] if "run" in s
    )
    assert "--skip-dependency-audit" not in ci_quality_runs

    release_wf = yaml.safe_load(
        (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    )
    release_quality_runs = "\n".join(
        str(s.get("run", "")) for s in release_wf["jobs"]["verify-quality"]["steps"] if "run" in s
    )
    assert "--skip-dependency-audit" not in release_quality_runs


def test_all_workflows_enforce_sha_pinning_least_privilege_concurrency_and_safe_caching() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    expected_uv_version = project["tool"]["imednet"]["quality-pins"]["uv"]

    workflow_paths = sorted((ROOT / ".github/workflows").glob("*.yml"))
    assert len(workflow_paths) == 13
    assert {p.name for p in workflow_paths} == set(EXPECTED_WORKFLOW_JOB_TIMEOUTS)

    total_jobs = 0
    setup_uv_sites: list[str] = []
    for wf_path in workflow_paths:
        wf_name = wf_path.name
        wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        _assert_workflow_security_and_timeouts(wf_name, wf)

        for job_id, job in wf["jobs"].items():
            for step in job.get("steps", []):
                uses = str(step.get("uses", ""))
                if uses.startswith("astral-sh/setup-uv@"):
                    step_with = step.get("with", {})
                    assert step_with.get("enable-cache") == "false", (
                        f"{wf_name}:{job_id} setup-uv must set enable-cache: 'false'"
                    )
                    assert step_with.get("version") == expected_uv_version, (
                        f"{wf_name}:{job_id} setup-uv must pin version {expected_uv_version!r}, "
                        f"got {step_with.get('version')!r}"
                    )
                    setup_uv_sites.append(f"{wf_name}:{job_id}")

        actual_timeouts = {
            job_id: _assert_job_timeout_minutes(
                f"{wf_name}:{job_id}",
                job,
                min_minutes=5,
                max_minutes=45,
            )
            for job_id, job in wf["jobs"].items()
            if "uses" not in job
        }
        assert actual_timeouts == EXPECTED_WORKFLOW_JOB_TIMEOUTS[wf_name]
        total_jobs += len(actual_timeouts)

    assert total_jobs == 55

    ci_wf = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    assurance_wf = yaml.safe_load(
        (ROOT / ".github/workflows/main-assurance.yml").read_text(encoding="utf-8")
    )

    for action_path in sorted((ROOT / ".github/actions").glob("*/action.yml")):
        composite = yaml.safe_load(action_path.read_text(encoding="utf-8"))
        for step in composite.get("runs", {}).get("steps", []):
            uses = str(step.get("uses", ""))
            if uses.startswith("astral-sh/setup-uv@"):
                step_with = step.get("with", {})
                assert step_with.get("enable-cache") == "false", (
                    f"{action_path.relative_to(ROOT)} setup-uv must set enable-cache: 'false'"
                )
                assert step_with.get("version") == expected_uv_version, (
                    f"{action_path.relative_to(ROOT)} setup-uv must pin version "
                    f"{expected_uv_version!r}, got {step_with.get('version')!r}"
                )
                setup_uv_sites.append(str(action_path.relative_to(ROOT)))
            if "run" in step:
                script = str(step["run"])
                assert not re.search(r"\buv\s+cache\s+prune\b[^\n]*--ci\b", script), (
                    f"{action_path.relative_to(ROOT)}:{step.get('name', 'unnamed')} "
                    "must not pass --ci to uv cache prune"
                )

    assert len(setup_uv_sites) == 5

    assert SETUP_WORKSPACE_ACTION_PATH.is_file()
    action = yaml.safe_load(SETUP_WORKSPACE_ACTION_PATH.read_text(encoding="utf-8"))
    assert action["runs"]["using"] == "composite"
    action_steps = action["runs"]["steps"]
    sha_action_re = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}$")
    for idx, step in enumerate(action_steps):
        if "uses" in step:
            uses = str(step["uses"])
            assert sha_action_re.match(uses), f"setup-workspace action step not SHA-pinned: {uses}"
            if uses.startswith("astral-sh/setup-uv@"):
                assert step.get("with", {}).get("enable-cache") == "false"
                assert step.get("with", {}).get("version") == expected_uv_version
            if uses.startswith(("actions/cache/restore@", "actions/cache/save@")):
                cache_path = str(step.get("with", {}).get("path", "")).strip()
                key = str(step.get("with", {}).get("key", ""))
                restore_keys = str(step.get("with", {}).get("restore-keys", ""))
                if cache_path == "~/.cache/uv":
                    assert key.startswith("uv-cache-v2-${{ runner.os }}-py")
                    assert key.endswith("-${{ hashFiles('uv.lock', 'build-constraints.txt') }}")
                    if uses.startswith("actions/cache/restore@"):
                        assert "uv-cache-v2-${{ runner.os }}-py" in restore_keys
                elif cache_path == "~/.cache/uvx-tools":
                    assert key.startswith("uvx-tools-v2-${{ runner.os }}-py")
                    assert key.endswith(
                        "-${{ hashFiles('pyproject.toml', 'uv.lock', '.github/requirements/semgrep-requirements.txt') }}"
                    )
                    if uses.startswith("actions/cache/restore@"):
                        assert "uvx-tools-v2-${{ runner.os }}-py" in restore_keys
            if uses.startswith("actions/cache/save@"):
                assert idx > 0
                prev_step = action_steps[idx - 1]
                prev_run = str(prev_step.get("run", ""))
                assert "uv cache prune" in prev_run
                assert not re.search(r"\buv\s+cache\s+prune\b[^\n]*--ci\b", prev_run)
                assert prev_step.get("if") == step.get("if")
                save_cond = " ".join(str(step.get("if", "")).split())
                assert "inputs.use-cache == 'true'" in save_cond
                assert "inputs.save-cache == 'true'" in save_cond
                assert "github.ref == 'refs/heads/main'" in save_cond
                assert "github.event_name != 'pull_request'" in save_cond
        if "run" in step:
            script = str(step["run"])
            assert "${{" not in script
            assert not re.search(r"\buv\s+cache\s+prune\b[^\n]*--ci\b", script)
            if "GITHUB_PATH" in script:
                assert '"$GITHUB_PATH"' in script

    sync_step = next(s for s in action_steps if "uv sync" in str(s.get("run", "")))
    assert "--locked --all-packages --all-extras" in sync_step["run"]
    assert (
        'export UV_BUILD_CONSTRAINT="$GITHUB_WORKSPACE/build-constraints.txt"' in sync_step["run"]
    )
    assert "--require-build-hashes" in sync_step["run"]
    assert "--preview-features build-dependency-hashes" in sync_step["run"]
    assert '"$GITHUB_WORKSPACE/.venv/bin" >> "$GITHUB_PATH"' in sync_step["run"]

    setup_job_count = 0
    for wf_name, expected_jobs in EXPECTED_SETUP_WORKSPACE_JOBS.items():
        wf = yaml.safe_load((ROOT / ".github/workflows" / wf_name).read_text(encoding="utf-8"))
        for job_id in expected_jobs:
            job_steps = wf["jobs"][job_id]["steps"]
            setup_indices = [
                idx for idx, s in enumerate(job_steps) if s.get("uses") == SETUP_WORKSPACE_USES
            ]
            assert len(setup_indices) == 1, (
                f"{wf_name}:{job_id} must invoke {SETUP_WORKSPACE_USES} exactly once"
            )
            checkout_indices = [
                idx
                for idx, s in enumerate(job_steps)
                if str(s.get("uses", "")).startswith("actions/checkout@")
            ]
            assert checkout_indices and checkout_indices[0] < setup_indices[0], (
                f"{wf_name}:{job_id} must run actions/checkout before {SETUP_WORKSPACE_USES}"
            )
            assert not any(
                str(s.get("uses", "")).startswith(("actions/setup-python@", "astral-sh/setup-uv@"))
                for s in job_steps
            ), (
                f"{wf_name}:{job_id} must not duplicate setup-python or setup-uv outside composite action"
            )
            setup_job_count += 1
    assert setup_job_count == 34

    # Verify uvx-tools cache ordering: restored in setup-workspace, pruned & saved AFTER run_quality_gates.py
    ci_quality_steps = ci_wf["jobs"]["quality"]["steps"]
    ci_quality_setup = next(s for s in ci_quality_steps if s.get("uses") == SETUP_WORKSPACE_USES)
    assert ci_quality_setup.get("with", {}).get("restore-uvx-tools-cache") == "true"

    assurance_quality_steps = assurance_wf["jobs"]["quality"]["steps"]
    assurance_quality_setup = next(
        s for s in assurance_quality_steps if s.get("uses") == SETUP_WORKSPACE_USES
    )
    assert assurance_quality_setup.get("with", {}).get("restore-uvx-tools-cache") == "true"
    quality_save_cond = " ".join(
        str(assurance_quality_setup.get("with", {}).get("save-cache", "")).split()
    )
    assert "github.event_name == 'push'" in quality_save_cond
    assert "github.ref == 'refs/heads/main'" in quality_save_cond
    quality_step_names = [s.get("name", "") for s in assurance_quality_steps]
    assert quality_step_names.index("Restore Mypy Cache") < quality_step_names.index(
        "Run Workspace Quality & Security Gates"
    )
    assert quality_step_names.index(
        "Run Workspace Quality & Security Gates"
    ) < quality_step_names.index("Prune uvx Tools Cache")
    assert quality_step_names.index("Prune uvx Tools Cache") < quality_step_names.index(
        "Save uvx Tools Cache"
    )
    uvx_tools_restore = next(s for s in action_steps if s.get("name") == "Restore uvx Tools Cache")
    uvx_tools_save = next(
        s for s in assurance_quality_steps if s.get("name") == "Save uvx Tools Cache"
    )
    hash_files_re = re.compile(r"\$\{\{\s*hashFiles\([^)]*\)\s*\}\}")
    restore_hash_match = hash_files_re.search(str(uvx_tools_restore["with"]["key"]))
    save_hash_match = hash_files_re.search(str(uvx_tools_save["with"]["key"]))
    assert restore_hash_match is not None
    assert save_hash_match is not None
    assert restore_hash_match.group(0) == save_hash_match.group(0)
    assert quality_step_names.index(
        "Run Workspace Quality & Security Gates"
    ) < quality_step_names.index("Save Mypy Cache")
    mypy_restore = next(s for s in assurance_quality_steps if s.get("name") == "Restore Mypy Cache")
    mypy_save = next(s for s in assurance_quality_steps if s.get("name") == "Save Mypy Cache")
    expected_mypy_key = "mypy-${{ runner.os }}-py3.12-${{ hashFiles('uv.lock', 'pyproject.toml') }}"
    assert mypy_restore.get("uses", "").startswith("actions/cache/restore@")
    assert mypy_restore["with"]["path"] == ".mypy_cache"
    assert mypy_restore["with"]["key"] == expected_mypy_key
    assert "restore-keys" not in mypy_restore.get("with", {})
    assert mypy_save["with"]["path"] == ".mypy_cache"
    assert mypy_save["with"]["key"] == expected_mypy_key
    assert f"steps.{mypy_restore['id']}.outputs.cache-hit != 'true'" in str(mypy_save.get("if", ""))

    ci_mypy_restore_steps = [
        (idx, s)
        for idx, s in enumerate(ci_quality_steps)
        if s.get("uses", "").startswith("actions/cache/restore@")
        and s.get("with", {}).get("path") == ".mypy_cache"
    ]
    assert len(ci_mypy_restore_steps) == 1
    ci_mypy_restore_idx, ci_mypy_restore = ci_mypy_restore_steps[0]
    ci_quality_run_idx = next(
        idx
        for idx, s in enumerate(ci_quality_steps)
        if s.get("name") == "Run Workspace Quality & Security Gates"
    )
    assert ci_mypy_restore.get("name") == "Restore Mypy Cache"
    assert ci_mypy_restore.get("with", {}).get("key") == expected_mypy_key
    assert "restore-keys" not in ci_mypy_restore.get("with", {})
    assert ci_mypy_restore_idx < ci_quality_run_idx

    test_core_steps = assurance_wf["jobs"]["test-core"]["steps"]
    test_core_setup = next(s for s in test_core_steps if s.get("uses") == SETUP_WORKSPACE_USES)
    test_core_save_cond = " ".join(
        str(test_core_setup.get("with", {}).get("save-cache", "")).split()
    )
    assert "github.event_name == 'push'" in test_core_save_cond
    assert "github.ref == 'refs/heads/main'" in test_core_save_cond
    assert "matrix.shard == 1" in test_core_save_cond
    assert "matrix.python-version == '3.12'" in test_core_save_cond
    assert "matrix.python-version == '3.13'" in test_core_save_cond
    assert "matrix.python-version == '3.14'" in test_core_save_cond

    test_plugins_steps = assurance_wf["jobs"]["test-plugins"]["steps"]
    test_plugins_setup = next(
        s for s in test_plugins_steps if s.get("uses") == SETUP_WORKSPACE_USES
    )
    test_plugins_save_cond = " ".join(
        str(test_plugins_setup.get("with", {}).get("save-cache", "")).split()
    )
    assert "github.event_name == 'push'" in test_plugins_save_cond
    assert "github.ref == 'refs/heads/main'" in test_plugins_save_cond
    assert "needs.plan.outputs.core_impacted != 'true'" in test_plugins_save_cond
    assert (
        "matrix.package == fromJSON(needs.plan.outputs.plugin_matrix)[0]" in test_plugins_save_cond
    )
    assert "matrix.python-version == '3.12'" in test_plugins_save_cond
    assert "matrix.python-version == '3.13'" in test_plugins_save_cond
    assert "matrix.python-version == '3.14'" in test_plugins_save_cond

    assert not any(
        s.get("uses", "").startswith("actions/cache/save@")
        and s.get("with", {}).get("path") == "~/.cache/uv"
        for s in ci_wf["jobs"]["fast-checks"]["steps"]
    )

    docs_steps = assurance_wf["jobs"]["docs"]["steps"]
    docs_runs = "\n".join(s.get("run", "") for s in docs_steps if "run" in s)
    assert "playwright==" not in docs_runs
    assert "--with playwright" not in docs_runs
    assert '--with "playwright' not in docs_runs
    assert docs_runs.count("uv run --locked --inexact --only-group playwright") >= 3
    assert "uv run --locked --inexact --group playwright pytest" in docs_runs
    expected_pw_key = (
        "playwright-chromium-${{ runner.os }}-${{ steps.playwright-version.outputs.version }}"
    )

    pw_restore = next(
        (
            s
            for s in docs_steps
            if s.get("uses", "").startswith("actions/cache/restore@")
            and s.get("with", {}).get("path") == "~/.cache/ms-playwright"
        ),
        None,
    )
    pw_save = next(
        (
            s
            for s in docs_steps
            if s.get("uses", "").startswith("actions/cache/save@")
            and s.get("with", {}).get("path") == "~/.cache/ms-playwright"
        ),
        None,
    )
    assert pw_restore is not None
    assert pw_save is not None
    assert pw_restore.get("with", {}).get("key") == expected_pw_key
    assert "restore-keys" not in pw_restore.get("with", {})
    assert pw_save.get("with", {}).get("key") == expected_pw_key
    assert f"steps.{pw_restore['id']}.outputs.cache-hit != 'true'" in str(pw_save.get("if", ""))

    capture_steps = assurance_wf["jobs"]["capture-assets"]["steps"]
    capture_runs = "\n".join(s.get("run", "") for s in capture_steps if "run" in s)
    assert "playwright==" not in capture_runs
    assert "--with playwright" not in capture_runs
    assert '--with "playwright' not in capture_runs
    assert capture_runs.count("uv run --locked --inexact --only-group playwright") >= 2
    assert (
        "uv run --locked --inexact --group docs --group playwright python "
        "scripts/capture_readme_assets.py"
    ) in capture_runs
    capture_pw_restore = next(
        (
            s
            for s in capture_steps
            if s.get("uses", "").startswith("actions/cache/restore@")
            and s.get("with", {}).get("path") == "~/.cache/ms-playwright"
        ),
        None,
    )
    assert capture_pw_restore is not None
    assert capture_pw_restore.get("with", {}).get("key") == expected_pw_key
    assert "restore-keys" not in capture_pw_restore.get("with", {})
    capture_install_bin = next(
        s for s in capture_steps if "playwright install chromium" in s.get("run", "")
    )
    assert (
        capture_install_bin.get("if")
        == f"steps.{capture_pw_restore['id']}.outputs.cache-hit != 'true'"
    )
    capture_install_deps = next(
        s for s in capture_steps if "playwright install-deps chromium" in s.get("run", "")
    )
    assert "if" not in capture_install_deps
    capture_script_step = next(
        s for s in capture_steps if "scripts/capture_readme_assets.py" in s.get("run", "")
    )
    assert "--group docs --group playwright" in capture_script_step["run"]
    assert "--no-project" not in capture_script_step["run"]

    quality_runs = "\n".join(
        s.get("run", "") for s in ci_wf["jobs"]["quality"]["steps"] if "run" in s
    )
    assurance_quality_runs = "\n".join(
        s.get("run", "") for s in assurance_wf["jobs"]["quality"]["steps"] if "run" in s
    )
    release_wf = yaml.safe_load(
        (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    )
    release_quality_runs = "\n".join(
        s.get("run", "") for s in release_wf["jobs"]["verify-quality"]["steps"] if "run" in s
    )
    assert "python scripts/run_quality_gates.py" in quality_runs
    assert "python scripts/run_quality_gates.py" in assurance_quality_runs
    assert "python scripts/run_quality_gates.py --with-pre-commit" in release_quality_runs
    for job_label, run_script in (
        ("ci.yml:quality", quality_runs),
        ("main-assurance.yml:quality", assurance_quality_runs),
        ("release.yml:verify-quality", release_quality_runs),
    ):
        for duplicated_pin in (
            '"pip-audit==',
            '"semgrep==',
            '"vulture==',
            '"pylint==',
            '"zizmor==',
        ):
            assert duplicated_pin not in run_script, (
                f"Duplicated tool pin {duplicated_pin} in {job_label}"
            )
        assert "--enable=similarities" not in run_script, job_label
        assert "--fail-under" not in run_script, job_label
        assert "requirements-txt" not in run_script, job_label
        assert "--ignore-vuln" not in run_script, job_label
        assert "UV_NO_CONFIG" not in run_script, job_label


@pytest.mark.parametrize("bad_timeout", [None, 0, -5, 61, 360, "15", True, 15.5])
def test_workflow_contract_rejects_invalid_job_timeouts_across_workflows(bad_timeout) -> None:
    for wf_path in sorted((ROOT / ".github/workflows").glob("*.yml")):
        wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        first_job_id = next(iter(wf["jobs"]))
        if bad_timeout is None:
            wf["jobs"][first_job_id].pop("timeout-minutes", None)
        else:
            wf["jobs"][first_job_id]["timeout-minutes"] = bad_timeout
        with pytest.raises(AssertionError):
            _assert_workflow_security_and_timeouts(wf_path.name, wf)


def test_cancel_closed_pr_ci_workflow_matches_ci_pr_concurrency_contract() -> None:
    ci_wf = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    cancel_wf = yaml.safe_load(
        (ROOT / ".github/workflows/cancel-closed-pr-ci.yml").read_text(encoding="utf-8")
    )

    triggers = cancel_wf.get("on") or cancel_wf.get(True)
    assert triggers == {"pull_request": {"types": ["closed"]}}
    assert cancel_wf["permissions"] == {}

    assert ci_wf["name"] == "CI"
    assert (
        ci_wf["concurrency"]["group"]
        == "${{ github.workflow }}-${{ github.event.pull_request.number || github.ref }}"
    )
    assert cancel_wf["concurrency"] == {
        "group": f"{ci_wf['name']}-${{{{ github.event.pull_request.number }}}}",
        "cancel-in-progress": True,
    }

    jobs = cancel_wf["jobs"]
    assert list(jobs) == ["cancel-ci"]
    job = jobs["cancel-ci"]
    assert job["if"] is False
    assert job["permissions"] == {}
    assert job["timeout-minutes"] == 5
    assert job["steps"] and all("uses" not in step for step in job["steps"])


@pytest.mark.parametrize(
    "bad_if",
    [
        "always()",
        "always() && !cancelled()",
        "always() && (steps.live_tests.outcome == 'success' || steps.live_tests.outcome == 'failure')",
        "always() && !cancelled() && (steps.unknown_step.outcome == 'success' || steps.unknown_step.outcome == 'failure')",
    ],
)
def test_workflow_contract_rejects_unguarded_always_upload_artifact(bad_if: str) -> None:
    wf = yaml.safe_load((ROOT / ".github/workflows/live-tests.yml").read_text(encoding="utf-8"))
    upload_step = next(
        s
        for s in wf["jobs"]["live-validation"]["steps"]
        if s.get("name") == "Save Verification Artifact"
    )
    upload_step["if"] = bad_if
    with pytest.raises(AssertionError, match="if-no-files-found: error"):
        _assert_workflow_security_and_timeouts("live-tests.yml", wf)


def test_codeql_workflow_enforces_advanced_setup_pr_concurrency_and_security() -> None:
    wf = yaml.safe_load((ROOT / ".github/workflows/codeql.yml").read_text(encoding="utf-8"))
    _assert_workflow_security_and_timeouts("codeql.yml", wf)

    triggers = wf.get("on") or wf.get(True)
    assert triggers["push"]["branches"] == ["main"]
    assert triggers["pull_request"]["branches"] == ["main"]
    assert set(triggers["pull_request"]["types"]) == {
        "opened",
        "synchronize",
        "reopened",
        "closed",
    }
    assert isinstance(triggers.get("schedule"), list) and len(triggers["schedule"]) == 1
    assert "cron" in triggers["schedule"][0]

    expected_concurrency_group = (
        "codeql-${{ github.event.pull_request.number || "
        "format('{0}-{1}', github.ref, github.event_name) }}"
    )
    assert wf["concurrency"] == {
        "group": expected_concurrency_group,
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }
    fallback_expr = wf["concurrency"]["group"].split("||", 1)[1]
    assert "github.event_name" in fallback_expr, (
        "codeql.yml concurrency.group must include github.event_name in the non-PR "
        "fallback branch so push, schedule, and workflow_dispatch cannot share a group"
    )
    assert wf["permissions"] == {}

    analyze = wf["jobs"]["analyze"]
    assert " ".join(str(analyze.get("if", "")).split()) == (
        "github.event_name != 'pull_request' || github.event.action != 'closed'"
    )
    assert analyze["timeout-minutes"] == EXPECTED_WORKFLOW_JOB_TIMEOUTS["codeql.yml"]["analyze"]
    assert analyze["permissions"] == {
        "actions": "read",
        "contents": "read",
        "security-events": "write",
    }
    assert analyze["strategy"]["fail-fast"] is False
    assert set(analyze["strategy"]["matrix"]["language"]) == {
        "actions",
        "javascript-typescript",
        "python",
    }

    sha_action_re = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}$")
    steps = analyze["steps"]
    checkout_step = next(s for s in steps if str(s.get("uses", "")).startswith("actions/checkout@"))
    assert sha_action_re.match(checkout_step["uses"])
    assert checkout_step.get("with", {}).get("persist-credentials") is False

    init_step = next(
        s for s in steps if str(s.get("uses", "")).startswith("github/codeql-action/init@")
    )
    assert sha_action_re.match(init_step["uses"])
    assert init_step.get("with", {}).get("languages") == "${{ matrix.language }}"

    analyze_step = next(
        s for s in steps if str(s.get("uses", "")).startswith("github/codeql-action/analyze@")
    )
    assert sha_action_re.match(analyze_step["uses"])


@pytest.mark.parametrize(
    "forbidden_action",
    [
        "github/codeql-action/init@915412ff23e8b7659517e607487dbeae018f2934",
        "github/codeql-action/analyze@915412ff23e8b7659517e607487dbeae018f2934",
    ],
)
def test_workflow_contract_rejects_codeql_actions_outside_codeql_workflow(
    forbidden_action: str,
) -> None:
    wf = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    wf["jobs"]["dependency-review"]["steps"].append(
        {"name": "Conflicting CodeQL step", "uses": forbidden_action}
    )
    with pytest.raises(AssertionError, match="outside codeql.yml"):
        _assert_workflow_security_and_timeouts("ci.yml", wf)


@pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("jq") is None,
    reason="Bash and jq are needed to verify plan and ci-gate scripts",
)
def test_ci_plan_outputs_and_ci_gate_evaluate_upstream_results(tmp_path: Path) -> None:
    pipeline = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    set_matrix_step = next(
        s for s in pipeline["jobs"]["plan"]["steps"] if s.get("id") == "set-matrix"
    )
    all_packages_json = (
        '["core","plugins-sinks","plugins-tui","plugins-workflows","providers-airflow"]'
    )
    for (
        event_name,
        changed_csv,
        renamed_csv,
        expected_quality,
        expected_docs,
        expected_build,
        expected_test,
        expected_supported_python,
    ) in (
        ("pull_request", "docs/index.rst,AGENTS.md", None, "false", "true", "[]", "[]", "false"),
        ("pull_request", "AGENTS.md", "", "false", "true", "[]", "[]", "false"),
        ("pull_request", "examples/demo.py", "", "true", "true", "[]", "[]", "false"),
        (
            "pull_request",
            "tests/unit/test_export_sinks_and_schema_caches.py",
            "",
            "true",
            "false",
            "[]",
            '["core"]',
            "false",
        ),
        (
            "merge_group",
            "tests/unit/test_export_sinks_and_schema_caches.py",
            "",
            "true",
            "false",
            "[]",
            '["core"]',
            "true",
        ),
        (
            "pull_request",
            "packages/core/src/imednet/deleted_module.py,docs/index.rst",
            "",
            "true",
            "true",
            '["core"]',
            all_packages_json,
            "true",
        ),
        (
            "pull_request",
            "docs/foo.md",
            "packages/core/src/imednet/foo.py,docs/foo.md",
            "true",
            "true",
            '["core"]',
            all_packages_json,
            "true",
        ),
        (
            "pull_request",
            "pyproject.toml",
            "",
            "true",
            "true",
            all_packages_json,
            all_packages_json,
            "true",
        ),
        (
            "merge_group",
            "",
            "",
            "true",
            "true",
            all_packages_json,
            all_packages_json,
            "true",
        ),
        (
            "workflow_dispatch",
            "README.md",
            "",
            "true",
            "true",
            all_packages_json,
            all_packages_json,
            "true",
        ),
        (
            "workflow_dispatch",
            "README.md",
            "AGENTS.md,README.md",
            "true",
            "true",
            all_packages_json,
            all_packages_json,
            "true",
        ),
    ):
        out_file = tmp_path / "github_output.txt"
        out_file.write_text("", encoding="utf-8")
        env = {
            **os.environ,
            "EVENT_NAME": event_name,
            "ALL_CHANGED_FILES": changed_csv,
            "GITHUB_OUTPUT": str(out_file),
        }
        if renamed_csv is None:
            env.pop("ALL_OLD_NEW_RENAMED_FILES", None)
        else:
            env["ALL_OLD_NEW_RENAMED_FILES"] = renamed_csv
        subprocess.run(
            [shutil.which("bash"), "-euo", "pipefail", "-c", set_matrix_step["run"]],
            cwd=ROOT,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        outputs = dict(
            line.split("=", 1) for line in out_file.read_text(encoding="utf-8").splitlines()
        )
        assert outputs["run_quality"] == expected_quality
        assert outputs["run_docs"] == expected_docs
        assert outputs["build_matrix"] == expected_build
        assert outputs["matrix"] == expected_test
        assert outputs["run_supported_python"] == expected_supported_python

    ci_gate_if = " ".join(str(pipeline["jobs"]["ci-gate"].get("if", "")).split())

    def _eval_ci_gate_if(expr: str, *, workflow_cancelled: bool) -> bool:
        tokens = {part.strip() for part in expr.split("&&")}
        if "always()" not in tokens:
            return False
        if "!cancelled()" in tokens and workflow_cancelled:
            return False
        return True

    assert _eval_ci_gate_if(ci_gate_if, workflow_cancelled=True) is False
    assert _eval_ci_gate_if(ci_gate_if, workflow_cancelled=False) is True

    gate_script = pipeline["jobs"]["ci-gate"]["steps"][0]["run"]
    for gate_env, needs_payload, expected_rc in (
        # Docs-only PR: skips tests, contracts, build, and supported-python -> passes
        (
            {
                "EVENT_NAME": "pull_request",
                "TEST_MATRIX": "[]",
                "CORE_IMPACTED": "false",
                "PLUGIN_MATRIX": "[]",
                "BUILD_MATRIX": "[]",
                "RUN_QUALITY": "false",
                "RUN_CONTRACTS": "false",
                "RUN_SUPPORTED_PYTHON": "false",
                "RUN_PACKAGING": "false",
                "RUN_INTEGRATION": "false",
                "RUN_DOCS": "true",
            },
            '{"dependency-review":{"result":"success"},"plan":{"result":"success"},'
            '"fast-checks":{"result":"success"},"quality":{"result":"skipped"},'
            '"test-core":{"result":"skipped"},"core-coverage":{"result":"skipped"},'
            '"test-plugins":{"result":"skipped"},"workspace-contracts":{"result":"skipped"},'
            '"build":{"result":"skipped"},'
            '"test-core-supported-python":{"result":"skipped"},'
            '"test-supported-python":{"result":"skipped"},'
            '"validate-package-consumption":{"result":"skipped"},'
            '"integration-sandbox":{"result":"skipped"},"docs":{"result":"success"}}',
            0,
        ),
        # Docs-only PR: dependency-review skipped -> blocks
        (
            {
                "EVENT_NAME": "pull_request",
                "TEST_MATRIX": "[]",
                "CORE_IMPACTED": "false",
                "PLUGIN_MATRIX": "[]",
                "BUILD_MATRIX": "[]",
                "RUN_QUALITY": "false",
                "RUN_CONTRACTS": "false",
                "RUN_SUPPORTED_PYTHON": "false",
                "RUN_PACKAGING": "false",
                "RUN_INTEGRATION": "false",
                "RUN_DOCS": "true",
            },
            '{"dependency-review":{"result":"skipped"},"plan":{"result":"success"},'
            '"fast-checks":{"result":"success"},"quality":{"result":"skipped"},'
            '"test-core":{"result":"skipped"},"core-coverage":{"result":"skipped"},'
            '"test-plugins":{"result":"skipped"},"workspace-contracts":{"result":"skipped"},'
            '"build":{"result":"skipped"},'
            '"test-core-supported-python":{"result":"skipped"},'
            '"test-supported-python":{"result":"skipped"},'
            '"validate-package-consumption":{"result":"skipped"},'
            '"integration-sandbox":{"result":"skipped"},"docs":{"result":"success"}}',
            1,
        ),
        # Docs-only PR: dependency-review failure -> blocks
        (
            {
                "EVENT_NAME": "pull_request",
                "TEST_MATRIX": "[]",
                "CORE_IMPACTED": "false",
                "PLUGIN_MATRIX": "[]",
                "BUILD_MATRIX": "[]",
                "RUN_QUALITY": "false",
                "RUN_CONTRACTS": "false",
                "RUN_SUPPORTED_PYTHON": "false",
                "RUN_PACKAGING": "false",
                "RUN_INTEGRATION": "false",
                "RUN_DOCS": "true",
            },
            '{"dependency-review":{"result":"failure"},"plan":{"result":"success"},'
            '"fast-checks":{"result":"success"},"quality":{"result":"skipped"},'
            '"test-core":{"result":"skipped"},"core-coverage":{"result":"skipped"},'
            '"test-plugins":{"result":"skipped"},"workspace-contracts":{"result":"skipped"},'
            '"build":{"result":"skipped"},'
            '"test-core-supported-python":{"result":"skipped"},'
            '"test-supported-python":{"result":"skipped"},'
            '"validate-package-consumption":{"result":"skipped"},'
            '"integration-sandbox":{"result":"skipped"},"docs":{"result":"success"}}',
            1,
        ),
        # Docs-impacting PR: docs unexpectedly skipped -> blocks
        (
            {
                "EVENT_NAME": "pull_request",
                "TEST_MATRIX": "[]",
                "CORE_IMPACTED": "false",
                "PLUGIN_MATRIX": "[]",
                "BUILD_MATRIX": "[]",
                "RUN_QUALITY": "false",
                "RUN_CONTRACTS": "false",
                "RUN_SUPPORTED_PYTHON": "false",
                "RUN_PACKAGING": "false",
                "RUN_INTEGRATION": "false",
                "RUN_DOCS": "true",
            },
            '{"dependency-review":{"result":"success"},"plan":{"result":"success"},'
            '"fast-checks":{"result":"success"},"quality":{"result":"skipped"},'
            '"test-core":{"result":"skipped"},"core-coverage":{"result":"skipped"},'
            '"test-plugins":{"result":"skipped"},"workspace-contracts":{"result":"skipped"},'
            '"build":{"result":"skipped"},'
            '"test-core-supported-python":{"result":"skipped"},'
            '"test-supported-python":{"result":"skipped"},'
            '"validate-package-consumption":{"result":"skipped"},'
            '"integration-sandbox":{"result":"skipped"},"docs":{"result":"skipped"}}',
            1,
        ),
        # Test-only PR: runs 3.12 tests + workspace-contracts + quality -> passes
        (
            {
                "EVENT_NAME": "pull_request",
                "TEST_MATRIX": '["core"]',
                "CORE_IMPACTED": "true",
                "PLUGIN_MATRIX": "[]",
                "BUILD_MATRIX": "[]",
                "RUN_QUALITY": "true",
                "RUN_CONTRACTS": "true",
                "RUN_SUPPORTED_PYTHON": "false",
                "RUN_PACKAGING": "false",
                "RUN_INTEGRATION": "false",
                "RUN_DOCS": "false",
            },
            '{"dependency-review":{"result":"success"},"plan":{"result":"success"},'
            '"fast-checks":{"result":"success"},"quality":{"result":"success"},'
            '"test-core":{"result":"success"},"core-coverage":{"result":"success"},'
            '"test-plugins":{"result":"skipped"},"workspace-contracts":{"result":"success"},'
            '"build":{"result":"skipped"},'
            '"test-core-supported-python":{"result":"skipped"},'
            '"test-supported-python":{"result":"skipped"},'
            '"validate-package-consumption":{"result":"skipped"},'
            '"integration-sandbox":{"result":"skipped"},"docs":{"result":"skipped"}}',
            0,
        ),
        # Workspace-contract-only PR: skips package matrices but requires workspace-contracts -> passes
        (
            {
                "EVENT_NAME": "pull_request",
                "TEST_MATRIX": "[]",
                "CORE_IMPACTED": "false",
                "PLUGIN_MATRIX": "[]",
                "BUILD_MATRIX": "[]",
                "RUN_QUALITY": "true",
                "RUN_CONTRACTS": "true",
                "RUN_SUPPORTED_PYTHON": "false",
                "RUN_PACKAGING": "false",
                "RUN_INTEGRATION": "false",
                "RUN_DOCS": "false",
            },
            '{"dependency-review":{"result":"success"},"plan":{"result":"success"},'
            '"fast-checks":{"result":"success"},"quality":{"result":"success"},'
            '"test-core":{"result":"skipped"},"core-coverage":{"result":"skipped"},'
            '"test-plugins":{"result":"skipped"},"workspace-contracts":{"result":"success"},'
            '"build":{"result":"skipped"},'
            '"test-core-supported-python":{"result":"skipped"},'
            '"test-supported-python":{"result":"skipped"},'
            '"validate-package-consumption":{"result":"skipped"},'
            '"integration-sandbox":{"result":"skipped"},"docs":{"result":"skipped"}}',
            0,
        ),
        # Package change PR: supported-python + workspace-contracts succeed -> passes
        (
            {
                "EVENT_NAME": "pull_request",
                "TEST_MATRIX": '["providers-airflow"]',
                "CORE_IMPACTED": "false",
                "PLUGIN_MATRIX": '["providers-airflow"]',
                "BUILD_MATRIX": '["providers-airflow"]',
                "RUN_QUALITY": "true",
                "RUN_CONTRACTS": "true",
                "RUN_SUPPORTED_PYTHON": "true",
                "RUN_PACKAGING": "false",
                "RUN_INTEGRATION": "false",
                "RUN_DOCS": "false",
            },
            '{"dependency-review":{"result":"success"},"plan":{"result":"success"},'
            '"fast-checks":{"result":"success"},"quality":{"result":"success"},'
            '"test-core":{"result":"skipped"},"core-coverage":{"result":"skipped"},'
            '"test-plugins":{"result":"success"},"workspace-contracts":{"result":"success"},'
            '"build":{"result":"success"},'
            '"test-core-supported-python":{"result":"skipped"},'
            '"test-supported-python":{"result":"success"},'
            '"validate-package-consumption":{"result":"skipped"},'
            '"integration-sandbox":{"result":"skipped"},"docs":{"result":"skipped"}}',
            0,
        ),
        # Package change PR: workspace-contracts unexpectedly skipped -> blocks
        (
            {
                "EVENT_NAME": "pull_request",
                "TEST_MATRIX": '["providers-airflow"]',
                "CORE_IMPACTED": "false",
                "PLUGIN_MATRIX": '["providers-airflow"]',
                "BUILD_MATRIX": '["providers-airflow"]',
                "RUN_QUALITY": "true",
                "RUN_CONTRACTS": "true",
                "RUN_SUPPORTED_PYTHON": "true",
                "RUN_PACKAGING": "false",
                "RUN_INTEGRATION": "false",
                "RUN_DOCS": "false",
            },
            '{"dependency-review":{"result":"success"},"plan":{"result":"success"},'
            '"fast-checks":{"result":"success"},"quality":{"result":"success"},'
            '"test-plugins":{"result":"success"},"workspace-contracts":{"result":"skipped"},'
            '"build":{"result":"success"},"test-supported-python":{"result":"success"}}',
            1,
        ),
        # Package change PR: supported-python fails -> blocks
        (
            {
                "EVENT_NAME": "pull_request",
                "TEST_MATRIX": '["providers-airflow"]',
                "CORE_IMPACTED": "false",
                "PLUGIN_MATRIX": '["providers-airflow"]',
                "BUILD_MATRIX": '["providers-airflow"]',
                "RUN_QUALITY": "true",
                "RUN_SUPPORTED_PYTHON": "true",
                "RUN_PACKAGING": "false",
                "RUN_INTEGRATION": "false",
                "RUN_DOCS": "false",
            },
            '{"dependency-review":{"result":"success"},"plan":{"result":"success"},'
            '"fast-checks":{"result":"success"},"quality":{"result":"success"},'
            '"test-plugins":{"result":"success"},"build":{"result":"success"},'
            '"test-supported-python":{"result":"failure"}}',
            1,
        ),
        # Package change PR: supported-python unexpectedly skipped -> blocks
        (
            {
                "EVENT_NAME": "pull_request",
                "TEST_MATRIX": '["providers-airflow"]',
                "CORE_IMPACTED": "false",
                "PLUGIN_MATRIX": '["providers-airflow"]',
                "BUILD_MATRIX": '["providers-airflow"]',
                "RUN_QUALITY": "true",
                "RUN_SUPPORTED_PYTHON": "true",
                "RUN_PACKAGING": "false",
                "RUN_INTEGRATION": "false",
                "RUN_DOCS": "false",
            },
            '{"dependency-review":{"result":"success"},"plan":{"result":"success"},'
            '"fast-checks":{"result":"success"},"quality":{"result":"success"},'
            '"test-plugins":{"result":"success"},"build":{"result":"success"},'
            '"test-supported-python":{"result":"skipped"}}',
            1,
        ),
        # Package change PR: supported-python missing from needs -> blocks
        (
            {
                "EVENT_NAME": "pull_request",
                "TEST_MATRIX": '["providers-airflow"]',
                "CORE_IMPACTED": "false",
                "PLUGIN_MATRIX": '["providers-airflow"]',
                "BUILD_MATRIX": '["providers-airflow"]',
                "RUN_QUALITY": "true",
                "RUN_SUPPORTED_PYTHON": "true",
                "RUN_PACKAGING": "false",
                "RUN_INTEGRATION": "false",
                "RUN_DOCS": "false",
            },
            '{"dependency-review":{"result":"success"},"plan":{"result":"success"},'
            '"fast-checks":{"result":"success"},"quality":{"result":"success"},'
            '"test-plugins":{"result":"success"},"build":{"result":"success"}}',
            1,
        ),
        # Merge-group run: dependency-review skipped is allowed; supported-python succeeds -> passes
        (
            {
                "EVENT_NAME": "merge_group",
                "TEST_MATRIX": '["core"]',
                "CORE_IMPACTED": "true",
                "PLUGIN_MATRIX": "[]",
                "BUILD_MATRIX": '["core"]',
                "RUN_QUALITY": "true",
                "RUN_CONTRACTS": "true",
                "RUN_SUPPORTED_PYTHON": "true",
                "RUN_PACKAGING": "true",
                "RUN_INTEGRATION": "false",
                "RUN_DOCS": "false",
            },
            '{"dependency-review":{"result":"skipped"},"plan":{"result":"success"},'
            '"fast-checks":{"result":"success"},"quality":{"result":"success"},'
            '"test-core":{"result":"success"},"core-coverage":{"result":"success"},'
            '"test-plugins":{"result":"skipped"},"workspace-contracts":{"result":"success"},'
            '"build":{"result":"success"},'
            '"test-core-supported-python":{"result":"success"},'
            '"test-supported-python":{"result":"skipped"},'
            '"validate-package-consumption":{"result":"success"},'
            '"integration-sandbox":{"result":"skipped"},"docs":{"result":"success"}}',
            0,
        ),
        # Merge-group run: core supported-python skipped or missing -> blocks
        (
            {
                "EVENT_NAME": "merge_group",
                "TEST_MATRIX": '["core"]',
                "CORE_IMPACTED": "true",
                "PLUGIN_MATRIX": "[]",
                "BUILD_MATRIX": "[]",
                "RUN_QUALITY": "true",
                "RUN_SUPPORTED_PYTHON": "true",
                "RUN_PACKAGING": "false",
                "RUN_INTEGRATION": "false",
                "RUN_DOCS": "false",
            },
            '{"dependency-review":{"result":"skipped"},"plan":{"result":"success"},'
            '"fast-checks":{"result":"success"},"quality":{"result":"success"},'
            '"test-core":{"result":"success"},"core-coverage":{"result":"success"},'
            '"test-core-supported-python":{"result":"skipped"},"docs":{"result":"success"}}',
            1,
        ),
        # Manual workflow_dispatch run: full matrix and integration-sandbox succeed -> passes
        (
            {
                "EVENT_NAME": "workflow_dispatch",
                "TEST_MATRIX": all_packages_json,
                "CORE_IMPACTED": "true",
                "PLUGIN_MATRIX": (
                    '["plugins-sinks","plugins-tui","plugins-workflows","providers-airflow"]'
                ),
                "BUILD_MATRIX": all_packages_json,
                "RUN_QUALITY": "true",
                "RUN_CONTRACTS": "true",
                "RUN_SUPPORTED_PYTHON": "true",
                "RUN_PACKAGING": "false",
                "RUN_INTEGRATION": "false",
                "RUN_DOCS": "false",
            },
            '{"dependency-review":{"result":"skipped"},"plan":{"result":"success"},'
            '"fast-checks":{"result":"success"},"quality":{"result":"success"},'
            '"test-core":{"result":"success"},"core-coverage":{"result":"success"},'
            '"test-plugins":{"result":"success"},"workspace-contracts":{"result":"success"},'
            '"build":{"result":"success"},'
            '"test-core-supported-python":{"result":"success"},'
            '"test-supported-python":{"result":"success"},'
            '"validate-package-consumption":{"result":"success"},'
            '"integration-sandbox":{"result":"success"},"docs":{"result":"success"}}',
            0,
        ),
        # Manual workflow_dispatch run: integration-sandbox skipped -> blocks
        (
            {
                "EVENT_NAME": "workflow_dispatch",
                "TEST_MATRIX": all_packages_json,
                "CORE_IMPACTED": "true",
                "PLUGIN_MATRIX": (
                    '["plugins-sinks","plugins-tui","plugins-workflows","providers-airflow"]'
                ),
                "BUILD_MATRIX": all_packages_json,
                "RUN_QUALITY": "true",
                "RUN_CONTRACTS": "true",
                "RUN_SUPPORTED_PYTHON": "true",
                "RUN_PACKAGING": "false",
                "RUN_INTEGRATION": "false",
                "RUN_DOCS": "false",
            },
            '{"dependency-review":{"result":"skipped"},"plan":{"result":"success"},'
            '"fast-checks":{"result":"success"},"quality":{"result":"success"},'
            '"test-core":{"result":"success"},"core-coverage":{"result":"success"},'
            '"test-plugins":{"result":"success"},"workspace-contracts":{"result":"success"},'
            '"build":{"result":"success"},'
            '"test-core-supported-python":{"result":"success"},'
            '"test-supported-python":{"result":"success"},'
            '"validate-package-consumption":{"result":"success"},'
            '"integration-sandbox":{"result":"skipped"},"docs":{"result":"success"}}',
            1,
        ),
        # Any cancelled job -> blocks
        (
            {
                "EVENT_NAME": "merge_group",
                "TEST_MATRIX": "[]",
                "CORE_IMPACTED": "false",
                "PLUGIN_MATRIX": "[]",
                "BUILD_MATRIX": "[]",
                "RUN_QUALITY": "true",
                "RUN_SUPPORTED_PYTHON": "false",
                "RUN_PACKAGING": "false",
                "RUN_INTEGRATION": "false",
                "RUN_DOCS": "false",
            },
            '{"plan":{"result":"success"},"fast-checks":{"result":"success"},'
            '"quality":{"result":"cancelled"},"docs":{"result":"success"}}',
            1,
        ),
    ):
        res = subprocess.run(
            [shutil.which("bash"), "-euo", "pipefail", "-c", gate_script],
            env={**os.environ, **gate_env, "NEEDS_JSON": needs_payload},
            check=False,
            capture_output=True,
            text=True,
        )
        assert res.returncode == expected_rc, f"stderr={res.stderr!r} stdout={res.stdout!r}"


def test_integration_sandbox_uses_compose_healthchecks_and_wait() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    assert "version" not in compose

    services = compose["services"]
    for service_name, expected_cmd in (
        ("mongodb", "mongosh"),
        ("neo4j", "cypher-shell"),
    ):
        assert service_name in services, f"Missing {service_name} service in docker-compose.yml"
        healthcheck = services[service_name].get("healthcheck")
        assert isinstance(healthcheck, dict), (
            f"{service_name} service must define a healthcheck block"
        )
        test_cmd = healthcheck.get("test")
        assert isinstance(test_cmd, list) and test_cmd, (
            f"{service_name} healthcheck must define a non-empty test command"
        )
        assert expected_cmd in " ".join(str(part) for part in test_cmd)
        for key in ("interval", "timeout", "retries", "start_period"):
            assert key in healthcheck, f"{service_name} healthcheck missing {key}"

    for wf_name in ("ci.yml", "main-assurance.yml"):
        pipeline = yaml.safe_load(
            (ROOT / ".github/workflows" / wf_name).read_text(encoding="utf-8")
        )
        sandbox_steps = pipeline["jobs"]["integration-sandbox"]["steps"]
        sandbox_step = next(
            s for s in sandbox_steps if s.get("name") == "Run Hermetic Integration Sandbox"
        )
        run_script = sandbox_step["run"]

        assert "docker compose up -d --wait" in run_script, wf_name
        assert "--wait-timeout" in run_script, wf_name
        assert "sleep 15" not in run_script, wf_name
        assert "trap 'docker compose down -v' EXIT" in run_script, wf_name
        assert run_script.index("trap 'docker compose down -v' EXIT") < run_script.index(
            "docker compose up -d --wait"
        ), wf_name
        assert "docker compose ps" in run_script, wf_name
        assert "docker compose logs" in run_script, wf_name
        assert (
            "IMEDNET_TEST_CONTAINERS=1 pytest "
            "packages/plugins-sinks/tests/integration/test_containerized_sinks.py -v"
        ) in run_script, wf_name


@pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("jq") is None,
    reason="Bash and jq are needed to verify main-assurance assurance-gate script",
)
def test_main_assurance_gate_evaluates_upstream_results() -> None:
    assurance = yaml.safe_load(
        (ROOT / ".github/workflows/main-assurance.yml").read_text(encoding="utf-8")
    )
    gate_script = assurance["jobs"]["assurance-gate"]["steps"][0]["run"]

    for gate_env, needs_payload, expected_rc in (
        # Push touching sinks: integration-sandbox & validate-package-consumption succeed -> passes
        (
            {
                "EVENT_NAME": "push",
                "TEST_MATRIX": '["plugins-sinks"]',
                "CORE_IMPACTED": "false",
                "PLUGIN_MATRIX": '["plugins-sinks"]',
                "BUILD_MATRIX": '["plugins-sinks"]',
                "RUN_QUALITY": "true",
                "RUN_CONTRACTS": "true",
                "RUN_INTEGRATION": "true",
                "RUN_DOCS": "true",
            },
            '{"plan":{"result":"success"},"fast-checks":{"result":"success"},'
            '"quality":{"result":"success"},"build":{"result":"success"},'
            '"test-core":{"result":"skipped"},"core-coverage":{"result":"skipped"},'
            '"test-plugins":{"result":"success"},"workspace-contracts":{"result":"success"},'
            '"validate-package-consumption":{"result":"success"},'
            '"integration-sandbox":{"result":"success"},"docs":{"result":"success"}}',
            0,
        ),
        # Push touching sinks: integration-sandbox unexpectedly skipped -> blocks
        (
            {
                "EVENT_NAME": "push",
                "TEST_MATRIX": '["plugins-sinks"]',
                "CORE_IMPACTED": "false",
                "PLUGIN_MATRIX": '["plugins-sinks"]',
                "BUILD_MATRIX": '["plugins-sinks"]',
                "RUN_QUALITY": "true",
                "RUN_CONTRACTS": "true",
                "RUN_INTEGRATION": "true",
                "RUN_DOCS": "true",
            },
            '{"plan":{"result":"success"},"fast-checks":{"result":"success"},'
            '"quality":{"result":"success"},"build":{"result":"success"},'
            '"test-core":{"result":"skipped"},"core-coverage":{"result":"skipped"},'
            '"test-plugins":{"result":"success"},"workspace-contracts":{"result":"success"},'
            '"validate-package-consumption":{"result":"success"},'
            '"integration-sandbox":{"result":"skipped"},"docs":{"result":"success"}}',
            1,
        ),
        # Push touching sinks: validate-package-consumption fails -> blocks
        (
            {
                "EVENT_NAME": "push",
                "TEST_MATRIX": '["plugins-sinks"]',
                "CORE_IMPACTED": "false",
                "PLUGIN_MATRIX": '["plugins-sinks"]',
                "BUILD_MATRIX": '["plugins-sinks"]',
                "RUN_QUALITY": "true",
                "RUN_CONTRACTS": "true",
                "RUN_INTEGRATION": "true",
                "RUN_DOCS": "true",
            },
            '{"plan":{"result":"success"},"fast-checks":{"result":"success"},'
            '"quality":{"result":"success"},"build":{"result":"success"},'
            '"test-core":{"result":"skipped"},"core-coverage":{"result":"skipped"},'
            '"test-plugins":{"result":"success"},"workspace-contracts":{"result":"success"},'
            '"validate-package-consumption":{"result":"failure"},'
            '"integration-sandbox":{"result":"success"},"docs":{"result":"success"}}',
            1,
        ),
        # Nightly schedule run: integration-sandbox is required even if RUN_INTEGRATION=false
        (
            {
                "EVENT_NAME": "schedule",
                "TEST_MATRIX": '["core","plugins-sinks"]',
                "CORE_IMPACTED": "true",
                "PLUGIN_MATRIX": '["plugins-sinks"]',
                "BUILD_MATRIX": '["core","plugins-sinks"]',
                "RUN_QUALITY": "true",
                "RUN_CONTRACTS": "true",
                "RUN_INTEGRATION": "false",
                "RUN_DOCS": "true",
            },
            '{"plan":{"result":"success"},"fast-checks":{"result":"success"},'
            '"quality":{"result":"success"},"build":{"result":"success"},'
            '"test-core":{"result":"success"},"core-coverage":{"result":"success"},'
            '"test-plugins":{"result":"success"},"workspace-contracts":{"result":"success"},'
            '"validate-package-consumption":{"result":"success"},'
            '"integration-sandbox":{"result":"success"},"docs":{"result":"success"}}',
            0,
        ),
        # Nightly schedule run: integration-sandbox skipped -> blocks
        (
            {
                "EVENT_NAME": "schedule",
                "TEST_MATRIX": '["core","plugins-sinks"]',
                "CORE_IMPACTED": "true",
                "PLUGIN_MATRIX": '["plugins-sinks"]',
                "BUILD_MATRIX": '["core","plugins-sinks"]',
                "RUN_QUALITY": "true",
                "RUN_CONTRACTS": "true",
                "RUN_INTEGRATION": "false",
                "RUN_DOCS": "true",
            },
            '{"plan":{"result":"success"},"fast-checks":{"result":"success"},'
            '"quality":{"result":"success"},"build":{"result":"success"},'
            '"test-core":{"result":"success"},"core-coverage":{"result":"success"},'
            '"test-plugins":{"result":"success"},"workspace-contracts":{"result":"success"},'
            '"validate-package-consumption":{"result":"success"},'
            '"integration-sandbox":{"result":"skipped"},"docs":{"result":"success"}}',
            1,
        ),
        # Docs-only push: skips quality/build/tests/consumption/integration -> passes
        (
            {
                "EVENT_NAME": "push",
                "TEST_MATRIX": "[]",
                "CORE_IMPACTED": "false",
                "PLUGIN_MATRIX": "[]",
                "BUILD_MATRIX": "[]",
                "RUN_QUALITY": "false",
                "RUN_CONTRACTS": "false",
                "RUN_INTEGRATION": "false",
                "RUN_DOCS": "true",
            },
            '{"plan":{"result":"success"},"fast-checks":{"result":"success"},'
            '"quality":{"result":"skipped"},"build":{"result":"skipped"},'
            '"test-core":{"result":"skipped"},"core-coverage":{"result":"skipped"},'
            '"test-plugins":{"result":"skipped"},"workspace-contracts":{"result":"skipped"},'
            '"validate-package-consumption":{"result":"skipped"},'
            '"integration-sandbox":{"result":"skipped"},"docs":{"result":"success"}}',
            0,
        ),
        # Manual workflow_dispatch: integration-sandbox skipped is allowed; docs required -> passes
        (
            {
                "EVENT_NAME": "workflow_dispatch",
                "TEST_MATRIX": '["core"]',
                "CORE_IMPACTED": "true",
                "PLUGIN_MATRIX": "[]",
                "BUILD_MATRIX": '["core"]',
                "RUN_QUALITY": "true",
                "RUN_CONTRACTS": "true",
                "RUN_INTEGRATION": "false",
                "RUN_DOCS": "true",
            },
            '{"plan":{"result":"success"},"fast-checks":{"result":"success"},'
            '"quality":{"result":"success"},"build":{"result":"success"},'
            '"test-core":{"result":"success"},"core-coverage":{"result":"success"},'
            '"test-plugins":{"result":"skipped"},"workspace-contracts":{"result":"success"},'
            '"validate-package-consumption":{"result":"success"},'
            '"integration-sandbox":{"result":"skipped"},"docs":{"result":"success"}}',
            0,
        ),
        # Push with empty build_matrix and core_impacted=true: build skipped, test-core & core-coverage succeed -> passes
        (
            {
                "EVENT_NAME": "push",
                "TEST_MATRIX": '["core"]',
                "CORE_IMPACTED": "true",
                "PLUGIN_MATRIX": "[]",
                "BUILD_MATRIX": "[]",
                "RUN_QUALITY": "true",
                "RUN_CONTRACTS": "true",
                "RUN_INTEGRATION": "false",
                "RUN_DOCS": "true",
            },
            '{"plan":{"result":"success"},"fast-checks":{"result":"success"},'
            '"quality":{"result":"success"},"build":{"result":"skipped"},'
            '"test-core":{"result":"success"},"core-coverage":{"result":"success"},'
            '"test-plugins":{"result":"skipped"},"workspace-contracts":{"result":"success"},'
            '"validate-package-consumption":{"result":"skipped"},'
            '"integration-sandbox":{"result":"skipped"},"docs":{"result":"success"}}',
            0,
        ),
        # Push with empty build_matrix and core_impacted=true: build skipped, core-coverage skipped -> blocks
        (
            {
                "EVENT_NAME": "push",
                "TEST_MATRIX": '["core"]',
                "CORE_IMPACTED": "true",
                "PLUGIN_MATRIX": "[]",
                "BUILD_MATRIX": "[]",
                "RUN_QUALITY": "true",
                "RUN_CONTRACTS": "true",
                "RUN_INTEGRATION": "false",
                "RUN_DOCS": "true",
            },
            '{"plan":{"result":"success"},"fast-checks":{"result":"success"},'
            '"quality":{"result":"success"},"build":{"result":"skipped"},'
            '"test-core":{"result":"success"},"core-coverage":{"result":"skipped"},'
            '"test-plugins":{"result":"skipped"},"workspace-contracts":{"result":"success"},'
            '"validate-package-consumption":{"result":"skipped"},'
            '"integration-sandbox":{"result":"skipped"},"docs":{"result":"success"}}',
            1,
        ),
        # Any cancelled job -> blocks
        (
            {
                "EVENT_NAME": "push",
                "TEST_MATRIX": "[]",
                "CORE_IMPACTED": "false",
                "PLUGIN_MATRIX": "[]",
                "BUILD_MATRIX": "[]",
                "RUN_QUALITY": "false",
                "RUN_CONTRACTS": "false",
                "RUN_INTEGRATION": "false",
                "RUN_DOCS": "true",
            },
            '{"plan":{"result":"success"},"fast-checks":{"result":"success"},'
            '"docs":{"result":"cancelled"}}',
            1,
        ),
    ):
        res = subprocess.run(
            [shutil.which("bash"), "-euo", "pipefail", "-c", gate_script],
            env={**os.environ, **gate_env, "NEEDS_JSON": needs_payload},
            check=False,
            capture_output=True,
            text=True,
        )
        assert res.returncode == expected_rc, f"stderr={res.stderr!r} stdout={res.stdout!r}"


def test_main_assurance_core_coverage_and_build_descendants_guard_skipped_build() -> None:
    assurance = yaml.safe_load(
        (ROOT / ".github/workflows/main-assurance.yml").read_text(encoding="utf-8")
    )
    jobs = assurance["jobs"]

    core_cov_if = " ".join(str(jobs["core-coverage"].get("if", "")).split())
    assert core_cov_if.startswith("always() && !cancelled()")
    assert "needs.plan.result == 'success'" in core_cov_if
    assert "needs.test-core.result == 'success'" in core_cov_if
    assert "needs.plan.outputs.core_impacted == 'true'" in core_cov_if

    def _transitive_needs(job_id: str) -> set[str]:
        visited: set[str] = set()
        raw_needs = jobs[job_id].get("needs", [])
        stack = [raw_needs] if isinstance(raw_needs, str) else list(raw_needs)
        while stack:
            dep = stack.pop()
            if dep in visited:
                continue
            visited.add(dep)
            dep_needs = jobs[dep].get("needs", [])
            stack.extend([dep_needs] if isinstance(dep_needs, str) else list(dep_needs))
        return visited

    for job_id, job_cfg in jobs.items():
        if "build" not in _transitive_needs(job_id):
            continue
        job_if = " ".join(str(job_cfg.get("if", "")).split())
        if "build_matrix != '[]'" in job_if:
            continue
        assert "always()" in job_if, (
            f"Job {job_id!r} transitively depends on 'build' without gating on "
            "build_matrix != '[]' and must declare always()"
        )
        assert "!cancelled()" in job_if, (
            f"Job {job_id!r} transitively depends on 'build' without gating on "
            "build_matrix != '[]' and must declare !cancelled()"
        )

    fast_save_corpus = next(
        step
        for step in jobs["fast-checks"]["steps"]
        if step.get("name") == "Save Fuzzing Corpus Cache"
    )
    fast_save_if = " ".join(str(fast_save_corpus.get("if", "")).split())
    assert "!cancelled()" in fast_save_if
    assert "github.ref == 'refs/heads/main'" in fast_save_if

    deep_steps = {step.get("name"): step for step in jobs["deep-fuzzing"]["steps"]}
    deep_save_corpus_if = " ".join(
        str(deep_steps["Save Fuzzing Corpus Cache"].get("if", "")).split()
    )
    assert "!cancelled()" in deep_save_corpus_if
    deep_report_step = deep_steps["Save Verification Artifact"]
    assert "!cancelled()" in str(deep_report_step.get("if", ""))
    assert deep_report_step.get("with", {}).get("retention-days") == 5


def test_ci_plan_gates_packaged_readmes_and_build_constraints_are_shared() -> None:
    from scripts.ci_plan import load_workspace_packages, plan_ci_impact
    from scripts.validate_package_consumption import BUILD_CONSTRAINTS_PATH

    workspace_packages = load_workspace_packages(ROOT)
    core_readme_plan = plan_ci_impact(["packages/core/README.md"], workspace_packages)
    assert core_readme_plan["quality"] is True
    assert core_readme_plan["docs"] is True
    assert "core" in core_readme_plan["build"]
    assert "core" in core_readme_plan["test"]

    changelog_plan = plan_ci_impact(["packages/core/CHANGELOG.md"], workspace_packages)
    assert changelog_plan == {
        "build": [],
        "test": [],
        "quality": False,
        "docs": True,
        "contracts": False,
    }

    from scripts import audit_dependencies

    assert BUILD_CONSTRAINTS_PATH == ROOT / "build-constraints.txt"
    pinned_build_packages = audit_dependencies.collect_build_constraint_packages(
        BUILD_CONSTRAINTS_PATH
    )
    assert ("hatchling", "1.33.0") in pinned_build_packages
    assert {
        "editables",
        "hatchling",
        "packaging",
        "pathspec",
        "pluggy",
        "tomlkit",
        "trove-classifiers",
    }.issubset({name for name, _ in pinned_build_packages})

    for workflow_rel in (
        ".github/workflows/ci.yml",
        ".github/workflows/main-assurance.yml",
        ".github/workflows/release.yml",
    ):
        workflow_text = (ROOT / workflow_rel).read_text(encoding="utf-8")
        assert "--build-constraints ../../build-constraints.txt" in workflow_text
        assert "--require-build-hashes" in workflow_text
        assert "--preview-features build-dependency-hashes" in workflow_text


DEPENDABOT_MAX_OPEN_PRS: dict[str, int] = {
    "uv": 10,
    "github-actions": 10,
    "docker-compose": 10,
    "pip": 10,
}
# These labels must already exist on GitHub, or Dependabot leaves them off.
DEPENDABOT_LABELS: dict[str, list[str]] = {
    "uv": ["dependencies", "python:uv"],
    "github-actions": ["dependencies", "github_actions"],
    "docker-compose": ["dependencies", "docker_compose"],
    "pip": ["dependencies", "python"],
}
DEPENDABOT_COMMIT_PREFIXES: dict[str, str] = {
    "uv": "chore",
    "github-actions": "ci",
    "docker-compose": "ci",
    "pip": "chore",
}
DEPENDABOT_UV_QUALITY_TOOLS: frozenset[str] = frozenset(
    {
        "ruff",
        "typos",
        "pylint",
        "mypy",
        "vulture",
        "zizmor",
        "pre-commit",
        "pip-audit",
    }
)
DEPENDABOT_UV_MANAGED_TOOLS: frozenset[str] = DEPENDABOT_UV_QUALITY_TOOLS
DEPENDABOT_PIP_ALLOWED_TOOLS: frozenset[str] = frozenset(
    {
        "editables",
        "hatchling",
        "packaging",
        "pathspec",
        "pluggy",
        "semgrep",
        "tomlkit",
        "trove-classifiers",
    }
)
DEPENDABOT_PIP_REQUIRED_DIRS: frozenset[str] = frozenset({"/", "/.github/requirements"})
DEPENDABOT_VALID_DAYS: frozenset[str] = frozenset(
    {"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"}
)
DEPENDABOT_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


def _validate_dependabot_schedule(ecosystem: str, schedule: object) -> tuple[str, str]:
    """Validate a Dependabot weekly UTC schedule block and return its (day, time) slot."""
    assert isinstance(schedule, dict) and schedule.get("interval") == "weekly", (
        f"{ecosystem!r} entry must use a weekly schedule"
    )
    day = schedule.get("day")
    assert isinstance(day, str) and day in DEPENDABOT_VALID_DAYS, (
        f"{ecosystem!r} schedule.day must be a lowercase weekday, got {day!r}"
    )
    time_value = schedule.get("time")
    assert isinstance(time_value, str) and DEPENDABOT_TIME_RE.fullmatch(time_value), (
        f"{ecosystem!r} schedule.time must be in HH:MM 24-hour format, got {time_value!r}"
    )
    timezone = schedule.get("timezone")
    assert timezone == "UTC", f"{ecosystem!r} schedule.timezone must be 'UTC', got {timezone!r}"
    return (day, time_value)


def _validate_dependabot_uv_groups(groups: dict[object, object]) -> None:
    """Validate that uv Dependabot groups partition runtime deps from quality tools."""
    dependencies = groups.get("dependencies")
    assert isinstance(dependencies, dict), "'uv' entry must define a 'dependencies' group"
    assert dependencies.get("patterns") == ["*"], (
        "'uv' group 'dependencies' must match patterns ['*']"
    )
    assert dependencies.get("dependency-type") != "development", (
        "'uv' group 'dependencies' must not split by dependency-type: 'development'"
    )
    exclude_patterns = dependencies.get("exclude-patterns")
    assert isinstance(exclude_patterns, list) and all(
        isinstance(pattern, str) for pattern in exclude_patterns
    ), "'uv' group 'dependencies' must define string exclude-patterns for quality tools"
    missing_excluded = sorted(DEPENDABOT_UV_QUALITY_TOOLS - set(exclude_patterns))
    assert not missing_excluded, (
        f"'uv' group 'dependencies' exclude-patterns is missing quality tools: {missing_excluded!r}"
    )
    assert set(exclude_patterns) == DEPENDABOT_UV_QUALITY_TOOLS and len(exclude_patterns) == len(
        DEPENDABOT_UV_QUALITY_TOOLS
    ), (
        "'uv' group 'dependencies' exclude-patterns must match "
        f"{sorted(DEPENDABOT_UV_QUALITY_TOOLS)!r}, got {exclude_patterns!r}"
    )

    linters = groups.get("linters-and-quality-tools")
    assert isinstance(linters, dict), "'uv' entry must define a 'linters-and-quality-tools' group"
    assert linters.get("dependency-type") != "development", (
        "'uv' group 'linters-and-quality-tools' must not use dependency-type: 'development'"
    )
    linter_patterns = linters.get("patterns")
    assert isinstance(linter_patterns, list) and all(
        isinstance(pattern, str) for pattern in linter_patterns
    ), "'uv' group 'linters-and-quality-tools' must define string patterns for quality tools"
    missing_linter_patterns = sorted(DEPENDABOT_UV_QUALITY_TOOLS - set(linter_patterns))
    assert not missing_linter_patterns, (
        "'uv' group 'linters-and-quality-tools' patterns is missing quality tools: "
        f"{missing_linter_patterns!r}"
    )
    assert set(linter_patterns) == DEPENDABOT_UV_QUALITY_TOOLS and len(linter_patterns) == len(
        DEPENDABOT_UV_QUALITY_TOOLS
    ), (
        "'uv' group 'linters-and-quality-tools' patterns must match "
        f"{sorted(DEPENDABOT_UV_QUALITY_TOOLS)!r}, got {linter_patterns!r}"
    )


def _validate_dependabot_groups(ecosystem: str, groups: object) -> None:
    """Validate Dependabot routine update groups exclude major and security updates."""
    assert isinstance(groups, dict) and groups, (
        f"{ecosystem!r} entry must define routine update groups"
    )
    for group_name, group_cfg in groups.items():
        assert isinstance(group_cfg, dict), f"{ecosystem!r} group {group_name!r} must be a mapping"
        assert group_cfg.get("applies-to") == "version-updates", (
            f"{ecosystem!r} group {group_name!r} must set applies-to: 'version-updates' "
            "so security updates stay unbundled on a fast lane"
        )
        update_types = group_cfg.get("update-types")
        assert isinstance(update_types, list), (
            f"{ecosystem!r} group {group_name!r} must define update-types"
        )
        assert "major" not in update_types, (
            f"{ecosystem!r} group {group_name!r} must exclude 'major' from routine groups"
        )
        assert set(update_types) == {"minor", "patch"} and len(update_types) == 2, (
            f"{ecosystem!r} group {group_name!r} must restrict update-types to "
            f"['minor', 'patch'], got {update_types!r}"
        )
    if ecosystem == "uv":
        _validate_dependabot_uv_groups(groups)


def _validate_dependabot_hardening_contract(config: dict[str, object]) -> None:
    """Validate Dependabot v2 PR caps, staggered UTC schedules, cooldowns, and grouping."""
    assert config.get("version") == 2, "Dependabot config must use schema version 2"
    updates = config.get("updates")
    assert isinstance(updates, list) and updates, "Dependabot updates list must be non-empty"

    entries_by_ecosystem: dict[str, list[dict[str, object]]] = {
        ecosystem: [] for ecosystem in DEPENDABOT_MAX_OPEN_PRS
    }
    for entry in updates:
        assert isinstance(entry, dict), "Each Dependabot update entry must be a mapping"
        ecosystem = entry.get("package-ecosystem")
        if isinstance(ecosystem, str) and ecosystem in entries_by_ecosystem:
            entries_by_ecosystem[ecosystem].append(entry)

    seen_slots: dict[tuple[str, str], str] = {}
    for ecosystem, max_open_prs in DEPENDABOT_MAX_OPEN_PRS.items():
        matches = entries_by_ecosystem[ecosystem]
        assert len(matches) == 1, (
            f"Dependabot must define a single {ecosystem!r} ecosystem entry, found {len(matches)}"
        )
        entry = matches[0]
        if ecosystem == "pip":
            raw_dirs = entry.get("directories")
            assert isinstance(raw_dirs, list) and set(raw_dirs) == DEPENDABOT_PIP_REQUIRED_DIRS, (
                f"'pip' entry must target directories {sorted(DEPENDABOT_PIP_REQUIRED_DIRS)!r}, "
                f"got {raw_dirs!r}"
            )
            allow_rules = entry.get("allow")
            assert isinstance(allow_rules, list) and allow_rules, (
                "'pip' entry must define a non-empty allow list scoped to isolated constraints"
            )
            allowed_names = {
                rule.get("dependency-name")
                for rule in allow_rules
                if isinstance(rule, dict) and isinstance(rule.get("dependency-name"), str)
            }
            assert allowed_names == DEPENDABOT_PIP_ALLOWED_TOOLS, (
                f"'pip' allow list must match {sorted(DEPENDABOT_PIP_ALLOWED_TOOLS)!r}, "
                f"got {sorted(allowed_names)!r}"
            )
        else:
            assert entry.get("directory") == "/", f"{ecosystem!r} entry must target directory '/'"

        open_pr_limit = entry.get("open-pull-requests-limit")
        assert (
            isinstance(open_pr_limit, int)
            and not isinstance(open_pr_limit, bool)
            and 0 < open_pr_limit <= max_open_prs
        ), (
            f"{ecosystem!r} open-pull-requests-limit must be an integer in 1..{max_open_prs}, "
            f"got {open_pr_limit!r}"
        )

        assert entry.get("labels") == DEPENDABOT_LABELS[ecosystem], (
            f"{ecosystem!r} labels must be {DEPENDABOT_LABELS[ecosystem]!r}, "
            f"got {entry.get('labels')!r}"
        )
        expected_commit = {"prefix": DEPENDABOT_COMMIT_PREFIXES[ecosystem], "include": "scope"}
        assert entry.get("commit-message") == expected_commit, (
            f"{ecosystem!r} commit-message must be {expected_commit!r}, "
            f"got {entry.get('commit-message')!r}"
        )

        slot = _validate_dependabot_schedule(ecosystem, entry.get("schedule"))
        assert slot not in seen_slots, (
            f"{ecosystem!r} schedule slot {slot!r} collides with {seen_slots[slot]!r}"
        )
        seen_slots[slot] = ecosystem

        cooldown = entry.get("cooldown")
        assert isinstance(cooldown, dict), f"{ecosystem!r} entry must define a cooldown block"
        default_days = cooldown.get("default-days")
        assert (
            isinstance(default_days, int)
            and not isinstance(default_days, bool)
            and default_days > 0
        ), f"{ecosystem!r} cooldown.default-days must be a positive integer, got {default_days!r}"

        _validate_dependabot_groups(ecosystem, entry.get("groups"))
        if ecosystem == "uv":
            _validate_dependabot_uv_ignores(entry.get("ignore"))


def _validate_dependabot_uv_ignores(ignores: object) -> None:
    """Validate that the uv Dependabot entry does not ignore managed quality tools."""
    if ignores is None:
        return
    assert isinstance(ignores, list), "'uv' ignore block must be a list when present"
    for rule in ignores:
        assert isinstance(rule, dict), "'uv' ignore rules must be mappings"
        dep_name = rule.get("dependency-name")
        assert dep_name not in DEPENDABOT_UV_MANAGED_TOOLS, (
            f"'uv' entry must not ignore {dep_name!r}; Dependabot manages quality tools directly"
        )


def test_dependabot_hardening_contract() -> None:
    """Guard .github/dependabot.yml PR caps, staggered schedules, cooldowns, and grouping."""
    config = yaml.safe_load((ROOT / ".github/dependabot.yml").read_text(encoding="utf-8"))
    assert isinstance(config, dict)
    _validate_dependabot_hardening_contract(config)

    # Negative check: removing a required ecosystem fails
    missing_compose = copy.deepcopy(config)
    missing_compose["updates"] = [
        entry
        for entry in missing_compose["updates"]
        if entry.get("package-ecosystem") != "docker-compose"
    ]
    with pytest.raises(AssertionError, match="docker-compose"):
        _validate_dependabot_hardening_contract(missing_compose)

    # Negative check: missing, zero, boolean, or over-cap open-pull-requests-limit fails
    missing_pr_limit = copy.deepcopy(config)
    missing_pr_limit["updates"][0].pop("open-pull-requests-limit")
    with pytest.raises(AssertionError, match="open-pull-requests-limit"):
        _validate_dependabot_hardening_contract(missing_pr_limit)

    zero_pr_limit = copy.deepcopy(config)
    zero_pr_limit["updates"][0]["open-pull-requests-limit"] = 0
    with pytest.raises(AssertionError, match="open-pull-requests-limit"):
        _validate_dependabot_hardening_contract(zero_pr_limit)

    bool_pr_limit = copy.deepcopy(config)
    bool_pr_limit["updates"][0]["open-pull-requests-limit"] = True
    with pytest.raises(AssertionError, match="open-pull-requests-limit"):
        _validate_dependabot_hardening_contract(bool_pr_limit)

    over_cap_pr_limit = copy.deepcopy(config)
    over_cap_pr_limit["updates"][1]["open-pull-requests-limit"] = 11
    with pytest.raises(AssertionError, match="open-pull-requests-limit"):
        _validate_dependabot_hardening_contract(over_cap_pr_limit)

    # Negative check: missing labels or a non-conventional commit prefix fails in any ecosystem
    for index in range(len(config["updates"])):
        missing_labels = copy.deepcopy(config)
        missing_labels["updates"][index].pop("labels")
        with pytest.raises(AssertionError, match="labels must be"):
            _validate_dependabot_hardening_contract(missing_labels)

        wrong_prefix = copy.deepcopy(config)
        wrong_prefix["updates"][index]["commit-message"]["prefix"] = "bump"
        with pytest.raises(AssertionError, match="commit-message must be"):
            _validate_dependabot_hardening_contract(wrong_prefix)

    # Negative check: missing schedule day, time, or timezone fails
    missing_day = copy.deepcopy(config)
    missing_day["updates"][0]["schedule"].pop("day")
    with pytest.raises(AssertionError, match=r"schedule\.day"):
        _validate_dependabot_hardening_contract(missing_day)

    missing_time = copy.deepcopy(config)
    missing_time["updates"][0]["schedule"].pop("time")
    with pytest.raises(AssertionError, match=r"schedule\.time"):
        _validate_dependabot_hardening_contract(missing_time)

    missing_timezone = copy.deepcopy(config)
    missing_timezone["updates"][0]["schedule"].pop("timezone")
    with pytest.raises(AssertionError, match=r"schedule\.timezone"):
        _validate_dependabot_hardening_contract(missing_timezone)

    # Negative check: colliding ecosystem schedule slots fail
    colliding_schedule = copy.deepcopy(config)
    colliding_schedule["updates"][1]["schedule"]["day"] = colliding_schedule["updates"][0][
        "schedule"
    ]["day"]
    colliding_schedule["updates"][1]["schedule"]["time"] = colliding_schedule["updates"][0][
        "schedule"
    ]["time"]
    with pytest.raises(AssertionError, match="collides"):
        _validate_dependabot_hardening_contract(colliding_schedule)

    # Negative check: removing cooldown or using a non-positive value fails
    missing_cooldown = copy.deepcopy(config)
    missing_cooldown["updates"][0].pop("cooldown")
    with pytest.raises(AssertionError, match="cooldown"):
        _validate_dependabot_hardening_contract(missing_cooldown)

    zero_cooldown = copy.deepcopy(config)
    zero_cooldown["updates"][0]["cooldown"]["default-days"] = 0
    with pytest.raises(AssertionError, match="default-days"):
        _validate_dependabot_hardening_contract(zero_cooldown)

    # Negative check: omitting applies-to: version-updates fails
    missing_applies_to = copy.deepcopy(config)
    missing_applies_to["updates"][0]["groups"]["dependencies"].pop("applies-to")
    with pytest.raises(AssertionError, match="applies-to"):
        _validate_dependabot_hardening_contract(missing_applies_to)

    # Negative check: bundling major updates in routine groups fails
    includes_major = copy.deepcopy(config)
    includes_major["updates"][1]["groups"]["actions"]["update-types"] = [
        "major",
        "minor",
        "patch",
    ]
    with pytest.raises(AssertionError, match="major"):
        _validate_dependabot_hardening_contract(includes_major)

    # Negative check: ignoring any managed quality tool in uv entry fails
    for tool in sorted(DEPENDABOT_UV_QUALITY_TOOLS):
        ignored_tool = copy.deepcopy(config)
        ignored_tool["updates"][0]["ignore"] = [{"dependency-name": tool}]
        with pytest.raises(AssertionError, match=re.escape(tool)):
            _validate_dependabot_hardening_contract(ignored_tool)

    # Negative check: missing exclude-patterns or dropping any quality tool from dependencies fails
    missing_exclude = copy.deepcopy(config)
    missing_exclude["updates"][0]["groups"]["dependencies"].pop("exclude-patterns")
    with pytest.raises(AssertionError, match="exclude-patterns"):
        _validate_dependabot_hardening_contract(missing_exclude)

    for tool in sorted(DEPENDABOT_UV_QUALITY_TOOLS):
        dropped_exclude = copy.deepcopy(config)
        dropped_exclude["updates"][0]["groups"]["dependencies"]["exclude-patterns"] = [
            pattern
            for pattern in dropped_exclude["updates"][0]["groups"]["dependencies"][
                "exclude-patterns"
            ]
            if pattern != tool
        ]
        with pytest.raises(AssertionError, match=re.escape(tool)):
            _validate_dependabot_hardening_contract(dropped_exclude)

    # Negative check: missing linters-and-quality-tools group or dropping any tool from it fails
    missing_linter_group = copy.deepcopy(config)
    missing_linter_group["updates"][0]["groups"].pop("linters-and-quality-tools")
    with pytest.raises(AssertionError, match="linters-and-quality-tools"):
        _validate_dependabot_hardening_contract(missing_linter_group)

    for tool in sorted(DEPENDABOT_UV_QUALITY_TOOLS):
        dropped_linter_pattern = copy.deepcopy(config)
        dropped_linter_pattern["updates"][0]["groups"]["linters-and-quality-tools"]["patterns"] = [
            pattern
            for pattern in dropped_linter_pattern["updates"][0]["groups"][
                "linters-and-quality-tools"
            ]["patterns"]
            if pattern != tool
        ]
        with pytest.raises(AssertionError, match=re.escape(tool)):
            _validate_dependabot_hardening_contract(dropped_linter_pattern)

    # Negative check: linters-and-quality-tools must keep applies-to and exclude major updates
    missing_linter_applies_to = copy.deepcopy(config)
    missing_linter_applies_to["updates"][0]["groups"]["linters-and-quality-tools"].pop("applies-to")
    with pytest.raises(AssertionError, match="applies-to"):
        _validate_dependabot_hardening_contract(missing_linter_applies_to)

    linter_major = copy.deepcopy(config)
    linter_major["updates"][0]["groups"]["linters-and-quality-tools"]["update-types"] = [
        "major",
        "minor",
        "patch",
    ]
    with pytest.raises(AssertionError, match="major"):
        _validate_dependabot_hardening_contract(linter_major)

    # Negative check: dependency-type: development is rejected on uv groups
    dev_type_split = copy.deepcopy(config)
    dev_type_split["updates"][0]["groups"]["dependencies"]["dependency-type"] = "development"
    with pytest.raises(AssertionError, match="dependency-type"):
        _validate_dependabot_hardening_contract(dev_type_split)

    # Negative check: removing pip ecosystem fails
    missing_pip = copy.deepcopy(config)
    missing_pip["updates"] = [
        entry for entry in missing_pip["updates"] if entry.get("package-ecosystem") != "pip"
    ]
    with pytest.raises(AssertionError, match="pip"):
        _validate_dependabot_hardening_contract(missing_pip)

    # Negative check: removing allow from pip entry fails
    unscoped_pip = copy.deepcopy(config)
    pip_entry = next(
        entry for entry in unscoped_pip["updates"] if entry.get("package-ecosystem") == "pip"
    )
    pip_entry.pop("allow")
    with pytest.raises(AssertionError, match="allow"):
        _validate_dependabot_hardening_contract(unscoped_pip)

    # Negative check: removing hatchling from pip allow list fails
    missing_hatchling_allow = copy.deepcopy(config)
    pip_entry = next(
        entry
        for entry in missing_hatchling_allow["updates"]
        if entry.get("package-ecosystem") == "pip"
    )
    pip_entry["allow"] = [
        rule for rule in pip_entry["allow"] if rule.get("dependency-name") != "hatchling"
    ]
    with pytest.raises(AssertionError, match="allow"):
        _validate_dependabot_hardening_contract(missing_hatchling_allow)


COMPOSE_PINNED_IMAGE_RE = re.compile(r"^[^@\s]+:[^@\s]+@sha256:[0-9a-f]{64}$")


def _validate_compose_image_digests(compose: dict[str, object]) -> None:
    """Validate that every docker-compose.yml service image pins a 64-char SHA-256 digest."""
    services = compose.get("services")
    assert isinstance(services, dict) and services, (
        "docker-compose.yml must define a non-empty services mapping"
    )
    for service_name, service_cfg in services.items():
        assert isinstance(service_cfg, dict), (
            f"docker-compose.yml service {service_name!r} must be a mapping"
        )
        image = service_cfg.get("image")
        assert isinstance(image, str) and image.strip(), (
            f"docker-compose.yml service {service_name!r} must define a non-empty image reference"
        )
        assert COMPOSE_PINNED_IMAGE_RE.match(image), (
            f"docker-compose.yml service {service_name!r} image {image!r} must include "
            "a release tag and a 64-character lowercase @sha256: digest"
        )


def test_docker_compose_images_are_pinned_with_sha256_digests() -> None:
    """Guard docker-compose.yml against mutable unpinned container image tags."""
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    assert isinstance(compose, dict)
    _validate_compose_image_digests(compose)

    # Negative check: unpinned tag fails
    unpinned = copy.deepcopy(compose)
    unpinned["services"]["mongodb"]["image"] = "mongo:8.0"
    with pytest.raises(AssertionError, match="@sha256:"):
        _validate_compose_image_digests(unpinned)

    # Negative check: malformed/truncated digest fails
    bad_digest = copy.deepcopy(compose)
    bad_digest["services"]["neo4j"]["image"] = "neo4j:5.26@sha256:deadbeef"
    with pytest.raises(AssertionError, match="@sha256:"):
        _validate_compose_image_digests(bad_digest)

    # Negative check: missing image fails
    missing_image = copy.deepcopy(compose)
    missing_image["services"]["mongodb"].pop("image")
    with pytest.raises(AssertionError, match="non-empty image"):
        _validate_compose_image_digests(missing_image)


def test_workflow_matrix_fail_fast_policy() -> None:
    """PR CI matrices fail fast on pull_request only; non-PR workflows keep fail-fast: false."""
    pr_only_expr = "${{ github.event_name == 'pull_request' }}"

    expected_policies: dict[str, tuple[set[str], str | bool]] = {
        "ci.yml": (
            {
                "test-core",
                "test-plugins",
                "test-core-supported-python",
                "test-supported-python",
            },
            pr_only_expr,
        ),
        "main-assurance.yml": (
            {
                "test-core",
                "test-plugins",
            },
            False,
        ),
        "release.yml": (
            {
                "build",
                "verify-test-core",
                "verify-test-plugins",
                "publish-companions",
            },
            False,
        ),
    }

    for wf_name, (expected_jobs, expected_fail_fast) in expected_policies.items():
        wf = yaml.safe_load((ROOT / ".github/workflows" / wf_name).read_text(encoding="utf-8"))
        matrix_jobs = {
            job_id: job
            for job_id, job in wf["jobs"].items()
            if isinstance(job, dict)
            and isinstance(job.get("strategy"), dict)
            and "matrix" in job["strategy"]
        }
        assert set(matrix_jobs) == expected_jobs, (
            f"{wf_name} matrix jobs mismatch: expected {sorted(expected_jobs)}, "
            f"got {sorted(matrix_jobs)}"
        )
        for job_id, job in matrix_jobs.items():
            actual_fail_fast = job["strategy"].get("fail-fast")
            if expected_fail_fast is False:
                assert actual_fail_fast is False, (
                    f"{wf_name}:{job_id} must keep strategy.fail-fast: false, "
                    f"got {actual_fail_fast!r}"
                )
            else:
                assert actual_fail_fast == expected_fail_fast, (
                    f"{wf_name}:{job_id} must set strategy.fail-fast to {expected_fail_fast!r}, "
                    f"got {actual_fail_fast!r}"
                )


def test_semgrep_hash_lock_and_local_ruleset_contract() -> None:
    """Semgrep must be hash-locked outside uv.lock and scan against a vendored local ruleset."""
    from scripts import run_semgrep

    semgrep_in_path = ROOT / ".github/requirements/semgrep-requirements.in"
    assert semgrep_in_path.is_file(), "Missing .github/requirements/semgrep-requirements.in"
    semgrep_in_lines = [
        line.strip()
        for line in semgrep_in_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert len(semgrep_in_lines) == 1 and re.fullmatch(
        r"semgrep==\d+\.\d+(?:\.\d+)?", semgrep_in_lines[0]
    ), f"Invalid semgrep-requirements.in content: {semgrep_in_lines!r}"
    expected_semgrep_pin = semgrep_in_lines[0]

    semgrep_reqs_path = ROOT / ".github/requirements/semgrep-requirements.txt"
    assert semgrep_reqs_path.is_file(), "Missing .github/requirements/semgrep-requirements.txt"
    semgrep_reqs_text = semgrep_reqs_path.read_text(encoding="utf-8")
    assert expected_semgrep_pin in semgrep_reqs_text, (
        f"semgrep-requirements.txt must match {expected_semgrep_pin!r} from semgrep-requirements.in"
    )
    run_semgrep.validate_requirements_file(semgrep_reqs_path)
    assert "--hash=sha256:" in semgrep_reqs_text

    # Confirm Semgrep remains isolated from uv.lock and [dependency-groups].
    uv_lock_text = (ROOT / "uv.lock").read_text(encoding="utf-8")
    assert 'name = "semgrep"' not in uv_lock_text

    semgrep_rules_path = ROOT / ".github/semgrep/security-audit.yml"
    assert semgrep_rules_path.is_file(), "Missing vendored .github/semgrep/security-audit.yml"
    semgrep_rules_text = semgrep_rules_path.read_text(encoding="utf-8")
    assert "Snapshot date:" in semgrep_rules_text
    assert "Upstream source:" in semgrep_rules_text
    parsed_semgrep_rules = yaml.safe_load(semgrep_rules_text)
    assert (
        isinstance(parsed_semgrep_rules, dict)
        and isinstance(parsed_semgrep_rules.get("rules"), list)
        and len(parsed_semgrep_rules["rules"]) > 0
    ), "Vendored .github/semgrep/security-audit.yml must define non-empty rules"

    run_semgrep_source = (ROOT / "scripts/run_semgrep.py").read_text(encoding="utf-8")
    assert "--require-hashes" in run_semgrep_source
    assert "--metrics" in run_semgrep_source
    assert "--error" in run_semgrep_source

    run_quality_gates_source = (ROOT / "scripts/run_quality_gates.py").read_text(encoding="utf-8")
    assert "scripts/run_semgrep.py" in run_quality_gates_source
    assert ".github/semgrep/security-audit.yml" in run_quality_gates_source
    assert re.search(r"(?<![A-Za-z0-9_.-])p/security-audit", run_quality_gates_source) is None
    assert "--config p/" not in run_quality_gates_source
