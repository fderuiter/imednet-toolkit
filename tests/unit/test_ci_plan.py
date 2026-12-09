import json
import subprocess
import sys
from pathlib import Path

from scripts.ci_plan import (
    PACKAGE_COVERAGE_MODULE,
    build_package_test_map,
    discover_non_live_test_files,
    is_ignored_path,
    is_quality_ignored_path,
    load_workspace_packages,
    parse_dependency_name,
    plan_ci_impact,
    plan_release_test_packages,
    select_tests_for_package,
)


def test_parse_dependency_name_simple():
    assert parse_dependency_name("requests") == "requests"
    assert parse_dependency_name("imednet-workflows") == "imednet-workflows"
    assert parse_dependency_name("my.package_name-123") == "my.package_name-123"


def test_parse_dependency_name_with_version():
    assert parse_dependency_name("requests>=2.0.0") == "requests"
    assert parse_dependency_name("requests<=2.0.0") == "requests"
    assert parse_dependency_name("requests==2.0.0") == "requests"
    assert parse_dependency_name("requests~=2.0.0") == "requests"
    assert parse_dependency_name("requests!=2.0.0") == "requests"
    assert parse_dependency_name("requests > 2.0.0") == "requests"
    assert parse_dependency_name("imednet-workflows < 0.6.0") == "imednet-workflows"


def test_parse_dependency_name_with_extras():
    assert parse_dependency_name("requests[security]") == "requests"
    assert parse_dependency_name("requests[security,socks]") == "requests"
    assert parse_dependency_name("requests [security]") == "requests"


def test_parse_dependency_name_with_extras_and_version():
    assert parse_dependency_name("requests[security]>=2.0.0") == "requests"
    assert parse_dependency_name("requests[security,socks] == 2.0.0") == "requests"


def test_parse_dependency_name_with_environment_markers():
    assert parse_dependency_name("requests; python_version < '3.8'") == "requests"
    assert parse_dependency_name("requests ; python_version < '3.8'") == "requests"
    assert parse_dependency_name("requests>=2.0.0; sys_platform == 'win32'") == "requests"
    assert parse_dependency_name("requests[security]; sys_platform == 'win32'") == "requests"
    assert parse_dependency_name("requests[security]>=2.0.0; sys_platform == 'win32'") == "requests"


def test_parse_dependency_name_edge_cases():
    assert parse_dependency_name("  requests  ") == "requests"
    assert parse_dependency_name("A") == "A"
    assert parse_dependency_name("1") == "1"
    assert parse_dependency_name("foo.bar-baz_qux") == "foo.bar-baz_qux"


def test_is_ignored_path_exempts_agents_docs_examples_and_markdown():
    assert is_ignored_path(".agents/skills/workflow-guide/agents/openai.yaml") is True
    assert is_ignored_path(r".agents\skills\wizard\template.sh") is True
    assert is_ignored_path("./.agents/skills.json") is True
    assert is_ignored_path("docs/agents/issue-tracker.md") is True
    assert is_ignored_path("examples/demo.py") is True
    assert is_ignored_path("AGENTS.md") is True
    assert is_ignored_path("scripts/setup_agent_harnesses.py") is False

    assert is_quality_ignored_path(".agents/skills/workflow-guide/agents/openai.yaml") is True
    assert is_quality_ignored_path("docs/agents/issue-tracker.md") is True
    assert is_quality_ignored_path("AGENTS.md") is True
    assert is_quality_ignored_path("examples/demo.py") is False
    assert is_quality_ignored_path("scripts/setup_agent_harnesses.py") is False


def test_plan_ci_impact_skips_packages_and_quality_for_docs_agents_and_markdown():
    packages = {
        "core": {"name": "imednet", "deps": []},
        "plugins-workflows": {"name": "imednet-workflows", "deps": ["imednet"]},
    }
    result = plan_ci_impact(
        [
            ".agents/skills/triage/SKILL.md",
            ".agents/skills/triage/agents/openai.yaml",
            "docs/how-to/verification.rst",
            "AGENTS.md",
        ],
        packages,
    )
    assert result == {"test": [], "build": [], "quality": False}


def test_plan_ci_impact_runs_quality_without_building_packages_for_examples():
    packages = {
        "core": {"name": "imednet", "deps": []},
        "plugins-workflows": {"name": "imednet-workflows", "deps": ["imednet"]},
    }
    assert plan_ci_impact(["examples/demo.py"], packages) == {
        "test": [],
        "build": [],
        "quality": True,
    }
    assert plan_ci_impact(["docs/index.rst", "examples/airflow/dag.py"], packages) == {
        "test": [],
        "build": [],
        "quality": True,
    }


def test_plan_ci_impact_falls_back_on_scripts_and_propagates_core_deps():
    packages = {
        "core": {"name": "imednet", "deps": []},
        "plugins-workflows": {"name": "imednet-workflows", "deps": ["imednet"]},
    }
    fallback = plan_ci_impact(["scripts/setup_agent_harnesses.py"], packages)
    assert set(fallback["test"]) == {"core", "plugins-workflows"}
    assert fallback["quality"] is True

    core_change = plan_ci_impact(["packages/core/src/imednet/client.py"], packages)
    assert core_change["build"] == ["core"]
    assert set(core_change["test"]) == {"core", "plugins-workflows"}
    assert core_change["quality"] is True


def test_plan_ci_impact_maps_top_level_tests_without_building_wheels():
    packages = {
        "core": {"name": "imednet", "deps": []},
        "plugins-sinks": {"name": "imednet-plugins-sinks", "deps": ["imednet"]},
        "plugins-tui": {"name": "imednet-tui", "deps": ["imednet"]},
        "plugins-workflows": {"name": "imednet-workflows", "deps": ["imednet"]},
        "providers-airflow": {"name": "apache-airflow-providers-imednet", "deps": ["imednet"]},
    }

    assert plan_ci_impact(
        ["tests/unit/test_airflow_operators.py"],
        packages,
    ) == {
        "build": [],
        "test": ["core", "providers-airflow"],
        "quality": True,
    }
    assert plan_ci_impact(
        ["tests/integration/test_airflow_dag.py"],
        packages,
    ) == {
        "build": [],
        "test": ["core", "plugins-workflows", "providers-airflow"],
        "quality": True,
    }
    assert plan_ci_impact(
        ["tests/unit/test_airflow_state_provider.py"],
        packages,
    ) == {
        "build": [],
        "test": ["core", "plugins-workflows"],
        "quality": True,
    }
    assert plan_ci_impact(
        ["tests/unit/test_job_poller.py"],
        packages,
    ) == {
        "build": [],
        "test": ["core"],
        "quality": True,
    }
    assert plan_ci_impact(
        [
            "tests/unit/test_workflows_data_extraction.py",
            "tests/unit/test_record_mapper.py",
            "tests/unit/test_state_ledger_providers.py",
            "tests/integration/test_sync_worker_integration.py",
            "tests/integration/test_workflows_integration.py",
        ],
        packages,
    ) == {
        "build": [],
        "test": ["core", "plugins-workflows"],
        "quality": True,
    }
    assert plan_ci_impact(
        ["tests/unit/tui/test_app_structure.py", "tests/unit/cli/test_tui_cli.py"],
        packages,
    ) == {
        "build": [],
        "test": ["core", "plugins-tui"],
        "quality": True,
    }
    assert plan_ci_impact(["tests/unit/test_client.py"], packages) == {
        "build": [],
        "test": ["core"],
        "quality": True,
    }
    assert plan_ci_impact(["tests/unit/test_export_sinks_and_schema_caches.py"], packages) == {
        "build": [],
        "test": ["core"],
        "quality": True,
    }
    # Deleted or nonexistent top-level test falls back safely to full workspace
    assert plan_ci_impact(["tests/unit/test_sinks_new.py"], packages) == {
        "build": list(packages.keys()),
        "test": list(packages.keys()),
        "quality": True,
    }
    assert plan_ci_impact(
        [
            "tests/unit/cli/test_cli_forms.py",
            "tests/unit/test_batch_validation_and_polling.py",
            "tests/unit/test_keyed_upserts_and_watermark_recovery.py",
            "tests/unit/test_scoped_sdtm_enrichment_standards_contracts.py",
            "tests/unit/test_tabular_import.py",
        ],
        packages,
    ) == {
        "build": [],
        "test": ["core", "plugins-workflows"],
        "quality": True,
    }
    assert plan_ci_impact(["tests/unit/test_mode_safe_plugin_protocols.py"], packages) == {
        "build": [],
        "test": ["core", "plugins-sinks", "plugins-workflows"],
        "quality": True,
    }
    assert plan_ci_impact(["tests/unit/test_spi_streaming_checkpoints.py"], packages) == {
        "build": [],
        "test": ["core", "plugins-sinks", "plugins-workflows", "providers-airflow"],
        "quality": True,
    }
    assert plan_ci_impact(["tests/unit/test_airflow_cas_and_wildcards.py"], packages) == {
        "build": [],
        "test": ["plugins-workflows", "providers-airflow"],
        "quality": True,
    }
    assert plan_ci_impact(["tests/unit/test_sink_phi_resolution_unification.py"], packages) == {
        "build": [],
        "test": ["core", "plugins-workflows"],
        "quality": True,
    }
    shared_test = plan_ci_impact(["tests/conftest.py"], packages)
    assert shared_test["build"] == []
    assert shared_test["test"] == list(packages.keys())
    assert shared_test["quality"] is True


def test_plan_ci_impact_preserves_full_workspace_fallback_for_lockfile_and_release_planner():
    packages = {
        "core": {"name": "imednet", "deps": []},
        "plugins-sinks": {"name": "imednet-plugins-sinks", "deps": ["imednet"]},
        "plugins-tui": {"name": "imednet-tui", "deps": ["imednet"]},
        "plugins-workflows": {"name": "imednet-workflows", "deps": ["imednet"]},
        "providers-airflow": {"name": "apache-airflow-providers-imednet", "deps": ["imednet"]},
    }
    for root_or_script_path in (
        "uv.lock",
        ".release-please-manifest.json",
        "scripts/release_plan.py",
    ):
        plan = plan_ci_impact([root_or_script_path], packages)
        assert plan == {
            "test": list(packages.keys()),
            "build": list(packages.keys()),
            "quality": True,
        }


def test_plan_ci_impact_handles_deleted_package_paths_and_cross_boundary_renames():
    packages = {
        "core": {"name": "imednet", "deps": []},
        "plugins-sinks": {"name": "imednet-plugins-sinks", "deps": ["imednet"]},
        "plugins-tui": {"name": "imednet-tui", "deps": ["imednet"]},
        "plugins-workflows": {"name": "imednet-workflows", "deps": ["imednet"]},
    }

    deleted_core_with_docs = plan_ci_impact(
        ["packages/core/src/imednet/nonexistent_deleted.py", "docs/index.rst"],
        packages,
    )
    assert deleted_core_with_docs == {
        "build": ["core"],
        "test": ["core", "plugins-sinks", "plugins-tui", "plugins-workflows"],
        "quality": True,
    }

    deleted_leaf_with_docs = plan_ci_impact(
        ["packages/plugins-tui/src/imednet_tui/nonexistent_deleted.py", "docs/index.rst"],
        packages,
    )
    assert deleted_leaf_with_docs == {
        "build": ["plugins-tui"],
        "test": ["plugins-tui"],
        "quality": True,
    }

    renamed_code_to_docs = plan_ci_impact(
        [
            "docs/foo.md",
            "packages/core/src/imednet/foo.py",
            "docs/foo.md",
        ],
        packages,
    )
    assert renamed_code_to_docs == {
        "build": ["core"],
        "test": ["core", "plugins-sinks", "plugins-tui", "plugins-workflows"],
        "quality": True,
    }

    renamed_across_packages = plan_ci_impact(
        [
            "packages/plugins-tui/src/imednet_tui/moved.py",
            "packages/plugins-sinks/src/imednet_sinks/moved.py",
            "packages/plugins-tui/src/imednet_tui/moved.py",
        ],
        packages,
    )
    assert renamed_across_packages == {
        "build": ["plugins-sinks", "plugins-tui"],
        "test": ["plugins-sinks", "plugins-tui"],
        "quality": True,
    }

    deleted_removed_package = plan_ci_impact(
        ["packages/removed-pkg/src/removed_pkg/module.py", "docs/index.rst"],
        packages,
    )
    assert deleted_removed_package == {
        "build": list(packages.keys()),
        "test": list(packages.keys()),
        "quality": True,
    }


def test_plan_ci_impact_propagates_one_hop_optional_dependents_for_plugins_sinks():
    packages = {
        "core": {
            "name": "imednet",
            "deps": [],
            "optional_deps": ["imednet-workflows", "imednet-plugins-sinks", "imednet-tui"],
        },
        "plugins-sinks": {
            "name": "imednet-plugins-sinks",
            "deps": ["imednet"],
            "optional_deps": [],
        },
        "plugins-tui": {"name": "imednet-tui", "deps": ["imednet"], "optional_deps": []},
        "plugins-workflows": {
            "name": "imednet-workflows",
            "deps": ["imednet"],
            "optional_deps": [],
        },
        "providers-airflow": {
            "name": "apache-airflow-providers-imednet",
            "deps": ["imednet", "imednet-workflows"],
            "optional_deps": ["imednet-plugins-sinks"],
        },
    }

    sinks_src_plan = plan_ci_impact(
        ["packages/plugins-sinks/src/imednet_sinks/plugin.py"], packages
    )
    assert sinks_src_plan == {
        "build": ["plugins-sinks"],
        "test": ["core", "plugins-sinks", "providers-airflow"],
        "quality": True,
    }

    sinks_test_plan = plan_ci_impact(["packages/plugins-sinks/tests/test_plugin.py"], packages)
    assert sinks_test_plan == {
        "build": [],
        "test": ["plugins-sinks"],
        "quality": True,
    }

    tui_src_plan = plan_ci_impact(["packages/plugins-tui/src/imednet_tui/app.py"], packages)
    assert tui_src_plan == {
        "build": ["plugins-tui"],
        "test": ["core", "plugins-tui"],
        "quality": True,
    }


def test_load_workspace_packages_parses_required_and_optional_dependencies(tmp_path: Path):
    core_dir = tmp_path / "packages" / "core"
    core_dir.mkdir(parents=True)
    (core_dir / "pyproject.toml").write_text(
        """
[project]
name = "imednet"
dependencies = [
    "httpx>=0.28.1,<0.29.0",
    "pydantic[email]>=2.11.3",
    "httpx>=0.28.0",
]

[project.optional-dependencies]
mongodb = ["imednet-plugins-sinks>=1.0.0", "pymongo>=4.0,<5.0"]
neo4j = ["imednet-plugins-sinks", "neo4j>=6.2.0"]
tui = ["imednet-tui; python_version >= '3.11'"]
""".strip(),
        encoding="utf-8",
    )

    sinks_dir = tmp_path / "packages" / "plugins-sinks"
    sinks_dir.mkdir(parents=True)
    (sinks_dir / "pyproject.toml").write_text(
        """
[project]
name = "imednet-plugins-sinks"
dependencies = ["imednet>=1.0.0,<2.0.0"]
""".strip(),
        encoding="utf-8",
    )

    loaded = load_workspace_packages(tmp_path)
    assert loaded == {
        "core": {
            "name": "imednet",
            "deps": ["httpx", "pydantic"],
            "optional_deps": ["imednet-plugins-sinks", "pymongo", "neo4j", "imednet-tui"],
        },
        "plugins-sinks": {
            "name": "imednet-plugins-sinks",
            "deps": ["imednet"],
            "optional_deps": [],
        },
    }

    repo_root = Path(__file__).resolve().parents[2]
    workspace_packages = load_workspace_packages(repo_root)
    assert "imednet-plugins-sinks" in workspace_packages["core"]["optional_deps"]
    assert "imednet-plugins-sinks" in workspace_packages["providers-airflow"]["optional_deps"]
    assert plan_ci_impact(
        ["packages/plugins-sinks/src/imednet_sinks/plugin.py"],
        workspace_packages,
    ) == {
        "build": ["plugins-sinks"],
        "test": ["core", "plugins-sinks", "providers-airflow"],
        "quality": True,
    }


def test_packaged_markdown_files_are_not_ignored_and_trigger_package_gates():
    for packaged_md in (
        "packages/core/README.md",
        "packages/plugins-tui/README.md",
        r"packages\core\README.md",
        "./packages/core/README.md",
        "packages/core/src/imednet/guide.md",
        "packages/plugins-sinks/src/imednet_sinks/templates/note.md",
    ):
        assert is_ignored_path(packaged_md) is False, packaged_md
        assert is_quality_ignored_path(packaged_md) is False, packaged_md

    for non_packaged_md in (
        "packages/core/CHANGELOG.md",
        "packages/plugins-tui/CHANGELOG.md",
        "packages/core/tests/README.md",
        "packages/README.md",
        "README.md",
        "AGENTS.md",
        "docs/agents/issue-tracker.md",
        ".agents/skills/triage/SKILL.md",
    ):
        assert is_ignored_path(non_packaged_md) is True, non_packaged_md
        assert is_quality_ignored_path(non_packaged_md) is True, non_packaged_md

    packages = {
        "core": {"name": "imednet", "deps": []},
        "plugins-workflows": {"name": "imednet-workflows", "deps": ["imednet"]},
        "plugins-tui": {"name": "imednet-tui", "deps": ["imednet"]},
    }
    assert plan_ci_impact(["packages/core/README.md"], packages) == {
        "build": ["core"],
        "test": ["core", "plugins-workflows", "plugins-tui"],
        "quality": True,
    }
    assert plan_ci_impact(["packages/core/src/imednet/guide.md"], packages) == {
        "build": ["core"],
        "test": ["core", "plugins-workflows", "plugins-tui"],
        "quality": True,
    }
    assert plan_ci_impact(["packages/plugins-tui/README.md"], packages) == {
        "build": ["plugins-tui"],
        "test": ["plugins-tui"],
        "quality": True,
    }
    assert plan_ci_impact(["packages/core/CHANGELOG.md"], packages) == {
        "build": [],
        "test": [],
        "quality": False,
    }


def test_ast_router_resolves_transitive_helpers_fixtures_and_handles_invalid_files(tmp_path: Path):
    packages = {
        "core": {"name": "imednet", "deps": [], "optional_deps": []},
        "plugins-workflows": {
            "name": "imednet-workflows",
            "deps": ["imednet"],
            "optional_deps": [],
        },
        "plugins-sinks": {
            "name": "imednet-plugins-sinks",
            "deps": ["imednet"],
            "optional_deps": [],
        },
        "plugins-tui": {"name": "imednet-tui", "deps": ["imednet"], "optional_deps": []},
        "providers-airflow": {
            "name": "apache-airflow-providers-imednet",
            "deps": ["imednet", "imednet-workflows"],
            "optional_deps": [],
        },
    }

    (tmp_path / "tests" / "fixtures").mkdir(parents=True)
    (tmp_path / "tests" / "utils").mkdir(parents=True)
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "live").mkdir(parents=True)

    (tmp_path / "tests" / "conftest.py").write_text(
        """
import pytest

@pytest.fixture
def wf_fixture():
    import imednet_workflows.state_ledger
    return imednet_workflows.state_ledger

@pytest.fixture
def wrapped_wf_fixture(wf_fixture):
    return wf_fixture
""".strip(),
        encoding="utf-8",
    )
    (tmp_path / "tests" / "fixtures" / "sink_helper.py").write_text(
        "import imednet_sinks.plugin\n", encoding="utf-8"
    )
    (tmp_path / "tests" / "utils" / "airflow_helper.py").write_text(
        "from airflow.providers.imednet import hooks\n", encoding="utf-8"
    )
    (tmp_path / "tests" / "unit" / "test_via_fixture.py").write_text(
        "def test_it(wrapped_wf_fixture):\n    assert wrapped_wf_fixture is not None\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "unit" / "test_via_helpers.py").write_text(
        "import tests.fixtures.sink_helper\nimport tests.utils.airflow_helper\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "unit" / "test_syntax_error.py").write_text(
        "def broken(:\n", encoding="utf-8"
    )
    (tmp_path / "tests" / "live" / "test_live_only.py").write_text(
        "import imednet_tui\n", encoding="utf-8"
    )

    assert plan_ci_impact(["tests/unit/test_via_fixture.py"], packages, repo_root=tmp_path) == {
        "build": [],
        "test": ["plugins-workflows"],
        "quality": True,
    }

    assert plan_ci_impact(["tests/unit/test_via_helpers.py"], packages, repo_root=tmp_path) == {
        "build": [],
        "test": ["plugins-sinks", "providers-airflow"],
        "quality": True,
    }

    # Unparseable or deleted test files fall back to full workspace selection
    for bad_path in ("tests/unit/test_syntax_error.py", "tests/unit/test_deleted.py"):
        assert plan_ci_impact([bad_path], packages, repo_root=tmp_path) == {
            "build": list(packages.keys()),
            "test": list(packages.keys()),
            "quality": True,
        }

    # Live tests are strictly excluded from discovery and selection
    discovered = discover_non_live_test_files(tmp_path)
    assert all(not p.startswith("tests/live/") for p in discovered)
    tui_selection = select_tests_for_package("plugins-tui", packages, repo_root=tmp_path)
    assert tui_selection == {
        "package": "plugins-tui",
        "cov_arg": "--cov=imednet_tui",
        "tests": [],
    }


def test_select_tests_and_release_test_packages_cli_and_audit():
    repo_root = Path(__file__).resolve().parents[2]
    packages = load_workspace_packages(repo_root)
    test_map = build_package_test_map(packages, repo_root=repo_root)

    # Zero live tests anywhere
    for pkg, tests in test_map.items():
        assert tests, f"Expected non-empty test list for {pkg}"
        assert all(not t.startswith("tests/live/") for t in tests)
        assert tests == sorted(set(tests))

    # Wrong-package routings eliminated
    assert "tests/unit/test_job_poller.py" in test_map["core"]
    assert "tests/unit/test_job_poller.py" not in test_map["plugins-workflows"]
    assert "tests/unit/cli/test_tui_cli.py" in test_map["plugins-tui"]
    assert "tests/unit/cli/test_tui_cli.py" not in test_map["plugins-workflows"]
    assert "tests/unit/test_airflow_state_provider.py" in test_map["core"]
    assert "tests/unit/test_airflow_state_provider.py" in test_map["plugins-workflows"]
    assert "tests/unit/test_airflow_state_provider.py" not in test_map["providers-airflow"]

    # Transitive conftest fixture and dynamic importlib tests map to core
    assert "tests/unit/test_core_async_client.py" in test_map["core"]
    assert "tests/unit/utils/test_json_logging.py" in test_map["core"]

    # Cross-package sink tests importing imednet_workflows are included in plugins-workflows
    assert "packages/plugins-sinks/tests/unit/test_sinks.py" in test_map["plugins-workflows"]

    # Every single-package PR and single-package release executes 100% of importing tests
    for pkg in packages:
        pr_plan = plan_ci_impact([f"packages/{pkg}/src/mod.py"], packages, repo_root=repo_root)
        release_test_pkgs = plan_release_test_packages([pkg], packages, repo_root=repo_root)
        assert pkg in pr_plan["test"]
        assert pkg in release_test_pkgs
        pr_executed = {t for p in pr_plan["test"] for t in test_map[p]}
        release_executed = {t for p in release_test_pkgs for t in test_map[p]}
        assert set(test_map[pkg]) <= pr_executed
        assert set(test_map[pkg]) <= release_executed

    # Release test-package propagation includes optional-dependencies and reverse AST test deps
    assert plan_release_test_packages([], packages, repo_root=repo_root) == []
    assert plan_release_test_packages(["core"], packages, repo_root=repo_root) == list(
        packages.keys()
    )
    assert plan_release_test_packages(["plugins-workflows"], packages, repo_root=repo_root) == [
        "core",
        "plugins-sinks",
        "plugins-workflows",
        "providers-airflow",
    ]
    assert plan_release_test_packages(["plugins-sinks"], packages, repo_root=repo_root) == [
        "core",
        "plugins-sinks",
        "providers-airflow",
    ]
    assert plan_release_test_packages(["plugins-tui"], packages, repo_root=repo_root) == [
        "core",
        "plugins-tui",
    ]
    assert plan_release_test_packages(["providers-airflow"], packages, repo_root=repo_root) == [
        "providers-airflow",
    ]

    # Verify CLI --select-tests (json and args) and --release-test-packages
    script = str(repo_root / "scripts" / "ci_plan.py")
    args_proc = subprocess.run(
        [sys.executable, script, "--select-tests", "plugins-tui", "--format", "args"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    lines = args_proc.stdout.splitlines()
    assert lines[0] == f"--cov={PACKAGE_COVERAGE_MODULE['plugins-tui']}"
    assert lines[1:] == test_map["plugins-tui"]

    rel_proc = subprocess.run(
        [sys.executable, script, "--release-test-packages", '["plugins-workflows"]'],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(rel_proc.stdout) == [
        "core",
        "plugins-sinks",
        "plugins-workflows",
        "providers-airflow",
    ]

    bad_proc = subprocess.run(
        [sys.executable, script, "--select-tests", "nonexistent-pkg"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_proc.returncode != 0
