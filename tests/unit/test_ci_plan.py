import json
from pathlib import Path

import pytest
from scripts.ci_plan import (
    PACKAGE_COVERAGE_TARGETS,
    WORKSPACE_CONTRACT_TESTS,
    discover_non_live_test_files,
    is_docs_impacting_path,
    is_ignored_path,
    is_live_test_path,
    is_quality_ignored_path,
    is_workspace_contract_test,
    load_workspace_packages,
    parse_dependency_name,
    plan_ci_impact,
    plan_release_test_packages,
    scan_test_file_packages,
    select_package_tests,
    select_workspace_contract_tests,
)
from scripts.ci_plan import (
    main as ci_plan_main,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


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
    assert result == {"test": [], "build": [], "quality": False, "docs": True, "contracts": False}


def test_plan_ci_impact_runs_quality_without_building_packages_for_examples():
    packages = {
        "core": {"name": "imednet", "deps": []},
        "plugins-workflows": {"name": "imednet-workflows", "deps": ["imednet"]},
    }
    assert plan_ci_impact(["examples/demo.py"], packages) == {
        "test": [],
        "build": [],
        "quality": True,
        "docs": True,
        "contracts": False,
    }
    assert plan_ci_impact(["docs/index.rst", "examples/airflow/dag.py"], packages) == {
        "test": [],
        "build": [],
        "quality": True,
        "docs": True,
        "contracts": False,
    }


def test_plan_ci_impact_falls_back_on_scripts_and_propagates_core_deps():
    packages = {
        "core": {"name": "imednet", "deps": []},
        "plugins-workflows": {"name": "imednet-workflows", "deps": ["imednet"]},
    }
    fallback = plan_ci_impact(["scripts/setup_agent_harnesses.py"], packages)
    assert set(fallback["test"]) == {"core", "plugins-workflows"}
    assert fallback["quality"] is True
    assert fallback["docs"] is True

    core_change = plan_ci_impact(["packages/core/src/imednet/client.py"], packages)
    assert core_change["build"] == ["core"]
    assert set(core_change["test"]) == {"core", "plugins-workflows"}
    assert core_change["quality"] is True
    assert core_change["docs"] is True


def test_plan_ci_impact_maps_top_level_tests_without_building_wheels():
    packages = {
        "core": {"name": "imednet", "deps": []},
        "plugins-sinks": {"name": "imednet-plugins-sinks", "deps": ["imednet"]},
        "plugins-tui": {"name": "imednet-tui", "deps": ["imednet"]},
        "plugins-workflows": {"name": "imednet-workflows", "deps": ["imednet"]},
        "providers-airflow": {"name": "apache-airflow-providers-imednet", "deps": ["imednet"]},
    }

    assert plan_ci_impact(
        ["tests/unit/test_airflow_operators.py", "tests/integration/test_airflow_dag.py"],
        packages,
    ) == {
        "build": [],
        "test": ["core", "plugins-workflows", "providers-airflow"],
        "quality": True,
        "docs": False,
        "contracts": True,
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
        "docs": False,
        "contracts": True,
    }
    assert plan_ci_impact(
        ["tests/unit/tui/test_app_structure.py", "tests/unit/cli/test_tui_cli.py"],
        packages,
    ) == {
        "build": [],
        "test": ["core", "plugins-tui"],
        "quality": True,
        "docs": False,
        "contracts": True,
    }
    assert plan_ci_impact(["tests/unit/test_client.py"], packages) == {
        "build": [],
        "test": ["core"],
        "quality": True,
        "docs": False,
        "contracts": True,
    }
    assert plan_ci_impact(["tests/unit/test_export_sinks_and_schema_caches.py"], packages) == {
        "build": [],
        "test": ["core"],
        "quality": True,
        "docs": False,
        "contracts": True,
    }
    assert plan_ci_impact(["tests/unit/test_airflow_state_provider.py"], packages) == {
        "build": [],
        "test": ["core", "plugins-workflows"],
        "quality": True,
        "docs": False,
        "contracts": True,
    }
    assert plan_ci_impact(["tests/unit/test_job_poller.py"], packages) == {
        "build": [],
        "test": ["core"],
        "quality": True,
        "docs": False,
        "contracts": True,
    }
    assert plan_ci_impact(
        [
            "tests/unit/cli/test_cli_forms.py",
            "tests/unit/test_batch_validation_and_polling.py",
            "tests/unit/test_idempotent_syncs_and_sdtm_lineage.py",
            "tests/unit/test_keyed_upserts_and_watermark_recovery.py",
            "tests/unit/test_mode_safe_plugin_protocols.py",
            "tests/unit/test_scoped_sdtm_enrichment_standards_contracts.py",
            "tests/unit/test_spi_streaming_checkpoints.py",
            "tests/unit/test_tabular_import.py",
        ],
        packages,
    ) == {
        "build": [],
        "test": ["core", "plugins-sinks", "plugins-workflows", "providers-airflow"],
        "quality": True,
        "docs": False,
        "contracts": True,
    }
    assert plan_ci_impact(["tests/unit/test_airflow_cas_and_wildcards.py"], packages) == {
        "build": [],
        "test": ["plugins-workflows", "providers-airflow"],
        "quality": True,
        "docs": False,
        "contracts": True,
    }
    assert plan_ci_impact(["tests/unit/test_sink_phi_resolution_unification.py"], packages) == {
        "build": [],
        "test": ["core", "plugins-workflows"],
        "quality": True,
        "docs": False,
        "contracts": True,
    }
    shared_test = plan_ci_impact(["tests/conftest.py"], packages)
    assert shared_test["build"] == []
    assert shared_test["test"] == list(packages.keys())
    assert shared_test["quality"] is True
    assert shared_test["docs"] is False
    assert shared_test["contracts"] is True

    for contract_test in WORKSPACE_CONTRACT_TESTS:
        assert plan_ci_impact([contract_test], packages) == {
            "build": [],
            "test": [],
            "quality": True,
            "docs": False,
            "contracts": True,
        }


def test_plan_ci_impact_preserves_full_workspace_fallback_for_lockfile_and_release_planner():
    packages = {
        "core": {"name": "imednet", "deps": []},
        "plugins-sinks": {"name": "imednet-plugins-sinks", "deps": ["imednet"]},
        "plugins-tui": {"name": "imednet-tui", "deps": ["imednet"]},
        "plugins-workflows": {"name": "imednet-workflows", "deps": ["imednet"]},
        "providers-airflow": {"name": "apache-airflow-providers-imednet", "deps": ["imednet"]},
    }
    for root_or_script_path, expected_docs in (
        ("uv.lock", True),
        (".release-please-manifest.json", True),
        ("scripts/release_plan.py", True),
    ):
        plan = plan_ci_impact([root_or_script_path], packages)
        assert plan == {
            "test": list(packages.keys()),
            "build": list(packages.keys()),
            "quality": True,
            "docs": expected_docs,
            "contracts": True,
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
        "docs": True,
        "contracts": True,
    }

    deleted_leaf_with_docs = plan_ci_impact(
        ["packages/plugins-tui/src/imednet_tui/nonexistent_deleted.py", "docs/index.rst"],
        packages,
    )
    assert deleted_leaf_with_docs == {
        "build": ["plugins-tui"],
        "test": ["plugins-tui"],
        "quality": True,
        "docs": True,
        "contracts": True,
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
        "docs": True,
        "contracts": True,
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
        "docs": True,
        "contracts": True,
    }

    deleted_removed_package = plan_ci_impact(
        ["packages/removed-pkg/src/removed_pkg/module.py", "docs/index.rst"],
        packages,
    )
    assert deleted_removed_package == {
        "build": list(packages.keys()),
        "test": list(packages.keys()),
        "quality": True,
        "docs": True,
        "contracts": True,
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
        "docs": True,
        "contracts": True,
    }

    sinks_test_plan = plan_ci_impact(["packages/plugins-sinks/tests/test_plugin.py"], packages)
    assert sinks_test_plan == {
        "build": [],
        "test": ["plugins-sinks"],
        "quality": True,
        "docs": False,
        "contracts": True,
    }

    tui_src_plan = plan_ci_impact(["packages/plugins-tui/src/imednet_tui/app.py"], packages)
    assert tui_src_plan == {
        "build": ["plugins-tui"],
        "test": ["core", "plugins-tui"],
        "quality": True,
        "docs": True,
        "contracts": True,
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
tui = ["imednet-tui; python_version >= '3.12'"]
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
        "docs": True,
        "contracts": True,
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
        "docs": True,
        "contracts": True,
    }
    assert plan_ci_impact(["packages/core/src/imednet/guide.md"], packages) == {
        "build": ["core"],
        "test": ["core", "plugins-workflows", "plugins-tui"],
        "quality": True,
        "docs": True,
        "contracts": True,
    }
    assert plan_ci_impact(["packages/plugins-tui/README.md"], packages) == {
        "build": ["plugins-tui"],
        "test": ["plugins-tui"],
        "quality": True,
        "docs": True,
        "contracts": True,
    }
    assert plan_ci_impact(["packages/core/CHANGELOG.md"], packages) == {
        "build": [],
        "test": [],
        "quality": False,
        "docs": True,
        "contracts": False,
    }


def test_plan_ci_impact_docs_flag_for_docs_sources_scripts_and_non_doc_paths():
    packages = {
        "core": {"name": "imednet", "deps": []},
        "plugins-workflows": {"name": "imednet-workflows", "deps": ["imednet"]},
        "plugins-tui": {"name": "imednet-tui", "deps": ["imednet"]},
    }

    for doc_path in (
        "docs/index.rst",
        "docs/how-to/verification.rst",
        r"docs\conf.py",
        "./docs/reference/api/imednet.rst",
        "README.md",
        "packages/core/README.md",
        "packages/plugins-tui/README.md",
        "CHANGELOG.md",
        "packages/core/CHANGELOG.md",
        "examples/demo.py",
        "examples/airflow/dag.py",
        "packages/core/pyproject.toml",
        ".release-please-manifest.json",
        "release-please-config.json",
        "imednet.postman_collection.json",
        "build-constraints.txt",
        "CONTRIBUTING.md",
        "CODE_OF_CONDUCT.md",
        "AGENTS.md",
        ".github/ISSUE_TEMPLATE/bug_report.yml",
        ".github/PULL_REQUEST_TEMPLATE.md",
        "scripts/build_docs.py",
        "scripts/generate_rest_reference.py",
        "scripts/typecheck_docs.py",
        "scripts/validate_diagrams.py",
        "scripts/validate_docs.py",
        "scripts/validate_showcases.py",
        "scripts/verify_pyodide_tutorials.py",
        "tests/unit/test_docs_accessibility.py",
        "tests/unit/docs_accessibility/test_diagrams.py",
        "pyproject.toml",
        "uv.lock",
        ".github/workflows/ci.yml",
        ".github/workflows/main-assurance.yml",
        "packages/core/src/imednet/client.py",
        "packages/plugins-tui/src/imednet_tui/app.py",
    ):
        assert is_docs_impacting_path(doc_path) is True, doc_path
        assert plan_ci_impact([doc_path], packages)["docs"] is True, doc_path

    for non_doc_path in (
        "tests/unit/test_client.py",
        "tests/unit/test_study_structure.py",
        "packages/plugins-tui/tests/test_app.py",
        ".agents/skills/triage/SKILL.md",
    ):
        assert is_docs_impacting_path(non_doc_path) is False, non_doc_path
        assert plan_ci_impact([non_doc_path], packages)["docs"] is False, non_doc_path

    for fallback_path in (
        "docker-compose.yml",
        "typos.toml",
        "scripts/ci_plan.py",
    ):
        assert is_docs_impacting_path(fallback_path) is False, fallback_path
        assert plan_ci_impact([fallback_path], packages)["docs"] is True, fallback_path

    assert plan_ci_impact(["tests/unit/test_study_structure.py"], packages) == {
        "build": [],
        "test": ["core", "plugins-workflows"],
        "quality": True,
        "docs": False,
        "contracts": True,
    }
    assert plan_ci_impact([], packages) == {
        "build": ["core", "plugins-workflows", "plugins-tui"],
        "test": ["core", "plugins-workflows", "plugins-tui"],
        "quality": True,
        "docs": True,
        "contracts": True,
    }


def test_ast_scanner_resolves_transitive_helpers_conftest_fixtures_and_fallbacks(tmp_path: Path):
    (tmp_path / "tests" / "fixtures").mkdir(parents=True)
    (tmp_path / "tests" / "utils").mkdir(parents=True)
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "live").mkdir(parents=True)

    (tmp_path / "tests" / "fixtures" / "wf_helper.py").write_text(
        "import imednet_workflows.data_extraction\n", encoding="utf-8"
    )
    (tmp_path / "tests" / "utils" / "airflow_helper.py").write_text(
        "from airflow.providers import imednet\n", encoding="utf-8"
    )
    (tmp_path / "tests" / "conftest.py").write_text(
        """
import pytest
from imednet_sinks.plugin import create_sinks

@pytest.fixture
def sink_fixture():
    return create_sinks()
""".strip(),
        encoding="utf-8",
    )
    (tmp_path / "tests" / "unit" / "test_transitive.py").write_text(
        """
from tests.fixtures import wf_helper
from tests.utils.airflow_helper import imednet

def test_uses_sink(sink_fixture):
    assert sink_fixture is not None
""".strip(),
        encoding="utf-8",
    )
    (tmp_path / "tests" / "unit" / "test_syntax_error.py").write_text(
        "def broken(:\n", encoding="utf-8"
    )
    (tmp_path / "tests" / "live" / "test_live_only.py").write_text(
        "import imednet_tui\n", encoding="utf-8"
    )

    packages = {
        "core": {"name": "imednet", "deps": [], "optional_deps": []},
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
            "optional_deps": [],
        },
    }

    assert scan_test_file_packages("tests/unit/test_transitive.py", repo_root=tmp_path) == {
        "plugins-workflows",
        "providers-airflow",
        "plugins-sinks",
    }

    # Deleted or unparseable test files fall back safely to all workspace packages.
    deleted_plan = plan_ci_impact(["tests/unit/test_deleted_away.py"], packages, repo_root=tmp_path)
    assert deleted_plan == {
        "build": [],
        "test": list(packages.keys()),
        "quality": True,
        "docs": False,
        "contracts": True,
    }
    broken_plan = plan_ci_impact(["tests/unit/test_syntax_error.py"], packages, repo_root=tmp_path)
    assert broken_plan == {
        "build": [],
        "test": list(packages.keys()),
        "quality": True,
        "docs": False,
        "contracts": True,
    }

    # tests/live/ is excluded from discovery, test selection, and AST routing.
    assert is_live_test_path("tests/live/test_live_only.py") is True
    assert "tests/live/test_live_only.py" not in discover_non_live_test_files(tmp_path)
    assert "tests/live/test_live_only.py" not in select_package_tests(
        "plugins-tui", repo_root=tmp_path
    )
    assert plan_ci_impact(["tests/live/test_live_only.py"], packages, repo_root=tmp_path) == {
        "build": [],
        "test": [],
        "quality": True,
        "docs": False,
        "contracts": False,
    }


def test_ci_plan_cli_select_tests_and_release_test_packages(capsys: pytest.CaptureFixture[str]):
    assert ci_plan_main(["--repo-root", str(REPO_ROOT), "--select-tests", "providers-airflow"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["package"] == "providers-airflow"
    assert payload["cov"] == "--cov=apache_airflow_providers_imednet"
    assert payload["cov_target"] == "apache_airflow_providers_imednet"
    assert payload["tests"] == sorted(payload["tests"])
    assert len(payload["tests"]) == 22
    assert "tests/unit/test_profiles.py" in payload["tests"]
    assert (
        "packages/providers-airflow/tests/test_export_operator_airflow3_dag.py"
        in (payload["tests"])
    )
    assert (
        "packages/providers-airflow/tests/test_trigger_result_resolution_policy.py"
        in (payload["tests"])
    )
    assert "tests/unit/test_airflow_state_provider.py" not in payload["tests"]

    assert ci_plan_main(["--repo-root", str(REPO_ROOT), "--select-contracts"]) == 0
    contracts_payload = json.loads(capsys.readouterr().out)
    assert contracts_payload["tests"] == sorted(WORKSPACE_CONTRACT_TESTS)
    assert set(contracts_payload["tests"]) == {
        "tests/unit/architecture/test_architecture.py",
        "tests/unit/test_pyproject_metadata.py",
        "tests/unit/test_workspace_dependency_ranges.py",
        "tests/unit/test_workspace_pep561_contracts.py",
    }

    assert (
        ci_plan_main(
            ["--repo-root", str(REPO_ROOT), "--release-test-packages", '["plugins-workflows"]']
        )
        == 0
    )
    release_tests = json.loads(capsys.readouterr().out)
    assert release_tests == ["core", "plugins-sinks", "plugins-workflows", "providers-airflow"]

    assert ci_plan_main(["--repo-root", str(REPO_ROOT), "--select-tests", "unknown"]) == 1
    assert ci_plan_main(["--repo-root", str(REPO_ROOT), "--release-test-packages", "not-json"]) == 1


def test_ast_routing_audit_zero_skipped_and_zero_wrong_package_routings():
    workspace_packages = load_workspace_packages(REPO_ROOT)
    all_non_live = discover_non_live_test_files(REPO_ROOT)
    assert all(not is_live_test_path(path) for path in all_non_live)

    contract_tests = set(select_workspace_contract_tests(repo_root=REPO_ROOT))
    assert contract_tests == set(WORKSPACE_CONTRACT_TESTS)
    assert contract_tests <= set(all_non_live)

    selected_by_pkg = {
        pkg: set(select_package_tests(pkg, repo_root=REPO_ROOT)) for pkg in PACKAGE_COVERAGE_TARGETS
    }

    # Workspace contract tests run once in the shared contract job, never inside package matrices.
    for pkg, selected in selected_by_pkg.items():
        overlap = selected & contract_tests
        assert not overlap, f"Workspace contract tests leaked into {pkg}: {sorted(overlap)}"

    # Verify zero accidental wrong-package executions for known regression files.
    assert "tests/unit/test_job_poller.py" not in selected_by_pkg["plugins-workflows"]
    assert "tests/unit/cli/test_tui_cli.py" not in selected_by_pkg["plugins-workflows"]
    assert "tests/unit/test_airflow_state_provider.py" not in selected_by_pkg["providers-airflow"]
    assert "tests/unit/test_airflow_state_provider.py" in selected_by_pkg["core"]
    assert "tests/unit/test_airflow_state_provider.py" in selected_by_pkg["plugins-workflows"]
    assert (
        "packages/providers-airflow/tests/test_export_operator_airflow3_dag.py"
        in selected_by_pkg["providers-airflow"]
    )

    # Map every non-live test file to the workspace packages it imports.
    imports_by_test = {
        rel_path: scan_test_file_packages(rel_path, repo_root=REPO_ROOT)
        for rel_path in all_non_live
    }

    # 1. Zero wrong-package routings: every routed file imports that package
    #    (except unowned repo-level meta tests in core and local packages/<pkg>/tests/).
    for pkg, selected in selected_by_pkg.items():
        for rel_path in selected:
            assert not is_workspace_contract_test(rel_path)
            imported = imports_by_test[rel_path]
            is_local_pkg_test = rel_path.startswith(f"packages/{pkg}/tests/")
            is_unowned_meta_in_core = (
                pkg == "core" and not imported and rel_path.startswith("tests/")
            )
            assert pkg in imported or is_local_pkg_test or is_unowned_meta_in_core, (
                f"{rel_path} routed to {pkg} without importing it (imports={sorted(imported)})"
            )

    # 2. Zero skipped suites for every single-package PR and single-package release
    #    (combining package matrices with the shared workspace contract suite).
    for pkg in workspace_packages:
        importing_tests = {
            rel_path
            for rel_path, imported in imports_by_test.items()
            if pkg in imported or rel_path.startswith(f"packages/{pkg}/tests/")
        }
        pr_plan = plan_ci_impact(
            [f"packages/{pkg}/src/dummy.py"], workspace_packages, repo_root=REPO_ROOT
        )
        assert pr_plan["contracts"] is True
        pr_executed = set().union(*(selected_by_pkg[p] for p in pr_plan["test"])) | contract_tests
        assert importing_tests <= pr_executed, (
            f"Single-package PR for {pkg} skipped: {sorted(importing_tests - pr_executed)}"
        )
        assert contract_tests <= pr_executed

        release_test_pkgs = plan_release_test_packages(
            [pkg], workspace_packages, repo_root=REPO_ROOT
        )
        release_executed = (
            set().union(*(selected_by_pkg[p] for p in release_test_pkgs)) | contract_tests
        )
        assert importing_tests <= release_executed, (
            f"Single-package release for {pkg} skipped: {sorted(importing_tests - release_executed)}"
        )
        assert contract_tests <= release_executed
