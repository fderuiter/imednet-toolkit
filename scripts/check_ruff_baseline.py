#!/usr/bin/env python3
"""Deterministic ratchet check for legacy Ruff complexity and line-length exemptions."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tomllib
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

RATCHETED_RULES = frozenset({"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915", "PLR0917"})
FORBIDDEN_GLOBAL_IGNORES = frozenset(
    {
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
)
WILDCARD_CHARS = ("*", "?", "[")

# Frozen legacy baseline for packages/*/src/ files. Contributors may only shrink this set
# by refactoring files and removing stale entries from pyproject.toml.
ALLOWED_LEGACY_BASELINE: dict[str, frozenset[str]] = {
    "packages/core/src/imednet/auth/oidc.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/core/src/imednet/auth/stores.py": frozenset({"C901", "E501", "PLR0913"}),
    "packages/core/src/imednet/cli/__init__.py": frozenset({"C901", "E501", "PLR0912", "PLR0915"}),
    "packages/core/src/imednet/cli/_redaction.py": frozenset({"E501"}),
    "packages/core/src/imednet/cli/auth/__init__.py": frozenset(
        {"C901", "E501", "PLR0912", "PLR0915"}
    ),
    "packages/core/src/imednet/cli/datadict/__init__.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0915"}
    ),
    "packages/core/src/imednet/cli/decorators.py": frozenset(
        {"C901", "E501", "PLR0912", "PLR0915"}
    ),
    "packages/core/src/imednet/cli/export/__init__.py": frozenset(
        {"C901", "E501", "PLR0912", "PLR0913", "PLR0915", "PLR0917"}
    ),
    "packages/core/src/imednet/cli/jobs/__init__.py": frozenset(
        {"C901", "E501", "PLR0913", "PLR0915", "PLR0917"}
    ),
    "packages/core/src/imednet/cli/records/__init__.py": frozenset(
        {"C901", "E501", "PLR0913", "PLR0915", "PLR0917"}
    ),
    "packages/core/src/imednet/cli/subjects/__init__.py": frozenset({"E501"}),
    "packages/core/src/imednet/cli/utils/_write_batch.py": frozenset({"C901", "E501", "PLR0913"}),
    "packages/core/src/imednet/cli/utils/args.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/core/src/imednet/cli/utils/commands.py": frozenset(
        {"C901", "PLR0913", "PLR0915", "PLR0917"}
    ),
    "packages/core/src/imednet/cli/utils/diagnostics.py": frozenset({"PLR0913"}),
    "packages/core/src/imednet/cli/utils/export.py": frozenset(
        {"C901", "E501", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/core/src/imednet/cli/utils/grid.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915", "PLR0917"}
    ),
    "packages/core/src/imednet/cli/utils/output.py": frozenset(
        {"C901", "PLR0911", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/core/src/imednet/cli/utils/profiles.py": frozenset({"C901", "PLR0911", "PLR0912"}),
    "packages/core/src/imednet/cli/utils/terminal.py": frozenset({"C901", "PLR0915"}),
    "packages/core/src/imednet/cli/utils/write_helpers.py": frozenset(
        {"C901", "E501", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/core/src/imednet/config.py": frozenset(
        {"C901", "E501", "PLR0912", "PLR0913", "PLR0915", "PLR0917"}
    ),
    "packages/core/src/imednet/core/base_client.py": frozenset({"PLR0912", "PLR0913", "PLR0917"}),
    "packages/core/src/imednet/core/context.py": frozenset({"C901", "E501", "PLR0911", "PLR0912"}),
    "packages/core/src/imednet/core/endpoint/base.py": frozenset({"C901", "PLR0912", "PLR0915"}),
    "packages/core/src/imednet/core/endpoint/dispatch.py": frozenset({"C901", "PLR0913"}),
    "packages/core/src/imednet/core/endpoint/operations/filter_get.py": frozenset(
        {"PLR0913", "PLR0917"}
    ),
    "packages/core/src/imednet/core/endpoint/operations/list.py": frozenset({"E501", "PLR0913"}),
    "packages/core/src/imednet/core/endpoint/operations/record_create.py": frozenset({"PLR0913"}),
    "packages/core/src/imednet/core/http/executor.py": frozenset({"E501"}),
    "packages/core/src/imednet/core/http_client_base.py": frozenset({"C901", "PLR0913", "PLR0917"}),
    "packages/core/src/imednet/core/operations/executor.py": frozenset({"PLR0913", "PLR0917"}),
    "packages/core/src/imednet/core/paginator.py": frozenset(
        {"C901", "E501", "PLR0912", "PLR0913", "PLR0915", "PLR0917"}
    ),
    "packages/core/src/imednet/core/parsing.py": frozenset({"E501"}),
    "packages/core/src/imednet/datadict/cdisc_builders.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/core/src/imednet/datadict/diff.py": frozenset({"C901", "PLR0912"}),
    "packages/core/src/imednet/datadict/emit.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/core/src/imednet/datadict/exchange.py": frozenset({"C901", "E501"}),
    "packages/core/src/imednet/datadict/loaders/api.py": frozenset({"C901", "PLR0911", "PLR0912"}),
    "packages/core/src/imednet/datadict/loaders/cdisc_odm.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915", "PLR0917"}
    ),
    "packages/core/src/imednet/datadict/loaders/csv_export.py": frozenset(
        {"C901", "E501", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/core/src/imednet/datadict/loaders/redcap.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0915"}
    ),
    "packages/core/src/imednet/datadict/logic.py": frozenset(
        {"C901", "PLR0911", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/core/src/imednet/datadict/models.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0915"}
    ),
    "packages/core/src/imednet/datadict/normalize.py": frozenset({"C901", "PLR0911", "PLR0912"}),
    "packages/core/src/imednet/datadict/schema.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/core/src/imednet/endpoints/jobs.py": frozenset({"E501", "PLR0911", "PLR0913"}),
    "packages/core/src/imednet/endpoints/records.py": frozenset({"E501", "PLR0913"}),
    "packages/core/src/imednet/endpoints/users.py": frozenset({"C901", "PLR0912"}),
    "packages/core/src/imednet/errors/api.py": frozenset({"C901", "PLR0912", "PLR0915"}),
    "packages/core/src/imednet/errors/base.py": frozenset({"PLR0913"}),
    "packages/core/src/imednet/errors/client.py": frozenset({"PLR0913"}),
    "packages/core/src/imednet/errors/export.py": frozenset({"PLR0913"}),
    "packages/core/src/imednet/errors/hints.py": frozenset({"PLR0911"}),
    "packages/core/src/imednet/errors/plugin.py": frozenset({"E501"}),
    "packages/core/src/imednet/errors/registry.py": frozenset({"C901", "PLR0911", "PLR0912"}),
    "packages/core/src/imednet/form_designer/builder.py": frozenset(
        {"C901", "PLR0912", "PLR0913", "PLR0917"}
    ),
    "packages/core/src/imednet/form_designer/client.py": frozenset({"C901"}),
    "packages/core/src/imednet/integrations/_export_contracts.py": frozenset({"E501"}),
    "packages/core/src/imednet/integrations/_record_timestamp_bounds.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0915"}
    ),
    "packages/core/src/imednet/integrations/cdisc_export.py": frozenset(
        {"C901", "E501", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/core/src/imednet/integrations/dispatcher.py": frozenset(
        {"C901", "PLR0911", "PLR0913"}
    ),
    "packages/core/src/imednet/integrations/enrichment.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/core/src/imednet/integrations/export.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915", "PLR0917"}
    ),
    "packages/core/src/imednet/integrations/parquet.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/core/src/imednet/integrations/sink_base.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915", "PLR0917"}
    ),
    "packages/core/src/imednet/models/_lifecycle.py": frozenset({"E501", "PLR0913", "PLR0917"}),
    "packages/core/src/imednet/models/base.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0915"}
    ),
    "packages/core/src/imednet/models/contract.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0915"}
    ),
    "packages/core/src/imednet/models/engine.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0915"}
    ),
    "packages/core/src/imednet/models/jobs.py": frozenset({"E501"}),
    "packages/core/src/imednet/models/queries.py": frozenset({"C901", "PLR0911", "PLR0912"}),
    "packages/core/src/imednet/models/record_revisions.py": frozenset({"E501"}),
    "packages/core/src/imednet/models/sdtm.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915", "PLR0917"}
    ),
    "packages/core/src/imednet/models/standards.py": frozenset({"C901", "E501", "PLR0911"}),
    "packages/core/src/imednet/models/study_config.py": frozenset({"E501"}),
    "packages/core/src/imednet/orchestration/logging.py": frozenset({"E501"}),
    "packages/core/src/imednet/orchestration/orchestrator.py": frozenset(
        {"C901", "E501", "PLR0913"}
    ),
    "packages/core/src/imednet/plugins.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0913", "PLR0917"}
    ),
    "packages/core/src/imednet/sdk.py": frozenset({"C901", "E501", "PLR0913", "PLR0917"}),
    "packages/core/src/imednet/sdk_convenience.py": frozenset({"E501", "PLR0911", "PLR0913"}),
    "packages/core/src/imednet/simulation/_fixtures.py": frozenset({"PLR0913"}),
    "packages/core/src/imednet/simulation/_jobs.py": frozenset(
        {"C901", "E501", "PLR0912", "PLR0915"}
    ),
    "packages/core/src/imednet/simulation/_records.py": frozenset(
        {"C901", "E501", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/core/src/imednet/simulation/_synthesis.py": frozenset({"E501"}),
    "packages/core/src/imednet/simulation/transport.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912"}
    ),
    "packages/core/src/imednet/spi/cli.py": frozenset({"E501"}),
    "packages/core/src/imednet/spi/facade.py": frozenset({"E501", "PLR0913"}),
    "packages/core/src/imednet/spi/sinks.py": frozenset({"PLR0913"}),
    "packages/core/src/imednet/testing/fake_data.py": frozenset({"PLR0911"}),
    "packages/core/src/imednet/utils/_revision_filters.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0915"}
    ),
    "packages/core/src/imednet/utils/arrow.py": frozenset({"C901", "E501", "PLR0912"}),
    "packages/core/src/imednet/utils/async_bridge.py": frozenset(
        {"C901", "PLR0911", "PLR0912", "PLR0913"}
    ),
    "packages/core/src/imednet/utils/batch_coordinator.py": frozenset(
        {"C901", "PLR0911", "PLR0913", "PLR0917"}
    ),
    "packages/core/src/imednet/utils/batch_results.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0915"}
    ),
    "packages/core/src/imednet/utils/dates.py": frozenset({"C901", "E501", "PLR0911", "PLR0912"}),
    "packages/core/src/imednet/utils/enrollment.py": frozenset(
        {"C901", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/core/src/imednet/utils/evaluator.py": frozenset(
        {"C901", "PLR0911", "PLR0912", "PLR0915"}
    ),
    "packages/core/src/imednet/utils/filters.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/core/src/imednet/utils/job_poller.py": frozenset(
        {"C901", "E501", "PLR0912", "PLR0913"}
    ),
    "packages/core/src/imednet/utils/pandas.py": frozenset({"C901", "PLR0913"}),
    "packages/core/src/imednet/utils/post_filter.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0913"}
    ),
    "packages/core/src/imednet/utils/record_filter_eval.py": frozenset(
        {"C901", "PLR0911", "PLR0912", "PLR0915"}
    ),
    "packages/core/src/imednet/utils/secrets.py": frozenset({"C901", "E501", "PLR0911"}),
    "packages/core/src/imednet/utils/security.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0915"}
    ),
    "packages/core/src/imednet/utils/tabular.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/core/src/imednet/utils/typing.py": frozenset({"E501"}),
    "packages/core/src/imednet/utils/url.py": frozenset({"E501"}),
    "packages/core/src/imednet/utils/validators.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912"}
    ),
    "packages/core/src/imednet/validation/_base.py": frozenset({"E501"}),
    "packages/core/src/imednet/validation/cache.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/plugins-sinks/src/imednet_sinks/document.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/plugins-sinks/src/imednet_sinks/graph.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/plugins-sinks/src/imednet_sinks/plugin.py": frozenset({"E501"}),
    "packages/plugins-sinks/src/imednet_sinks/warehouse.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915", "PLR0917"}
    ),
    "packages/plugins-tui/src/imednet_tui/app.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/plugins-tui/src/imednet_tui/cli.py": frozenset(
        {"C901", "E501", "PLR0912", "PLR0915"}
    ),
    "packages/plugins-tui/src/imednet_tui/palette.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0915"}
    ),
    "packages/plugins-tui/src/imednet_tui/profiles_modal.py": frozenset({"E501"}),
    "packages/plugins-workflows/src/imednet_workflows/_airflow_cas.py": frozenset(
        {"C901", "E501", "PLR0912", "PLR0913", "PLR0915", "PLR0917"}
    ),
    "packages/plugins-workflows/src/imednet_workflows/_audit_cli.py": frozenset(
        {"C901", "E501", "PLR0912", "PLR0913", "PLR0915", "PLR0917"}
    ),
    "packages/plugins-workflows/src/imednet_workflows/_config_cli.py": frozenset({"E501"}),
    "packages/plugins-workflows/src/imednet_workflows/_filter_bounds.py": frozenset({"C901"}),
    "packages/plugins-workflows/src/imednet_workflows/_store_paths.py": frozenset(
        {"E501", "PLR0911"}
    ),
    "packages/plugins-workflows/src/imednet_workflows/_workflow_helpers.py": frozenset(
        {"C901", "PLR0913", "PLR0917"}
    ),
    "packages/plugins-workflows/src/imednet_workflows/cached_loader.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/plugins-workflows/src/imednet_workflows/cli.py": frozenset(
        {"C901", "E501", "PLR0912", "PLR0913", "PLR0915", "PLR0917"}
    ),
    "packages/plugins-workflows/src/imednet_workflows/config_version_control.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0915"}
    ),
    "packages/plugins-workflows/src/imednet_workflows/data_extraction.py": frozenset(
        {"C901", "E501", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/plugins-workflows/src/imednet_workflows/duckdb_centralizer.py": frozenset(
        {"C901", "E501", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/plugins-workflows/src/imednet_workflows/extraction_engine.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0915"}
    ),
    "packages/plugins-workflows/src/imednet_workflows/query_management.py": frozenset(
        {"C901", "E501", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/plugins-workflows/src/imednet_workflows/record_mapper.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/plugins-workflows/src/imednet_workflows/record_update.py": frozenset(
        {"E501", "PLR0913", "PLR0917"}
    ),
    "packages/plugins-workflows/src/imednet_workflows/register_subjects.py": frozenset(
        {"E501", "PLR0913", "PLR0917"}
    ),
    "packages/plugins-workflows/src/imednet_workflows/state_ledger.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915", "PLR0917"}
    ),
    "packages/plugins-workflows/src/imednet_workflows/sync_worker.py": frozenset(
        {"C901", "PLR0912"}
    ),
    "packages/plugins-workflows/src/imednet_workflows/triage_store.py": frozenset({"PLR0913"}),
    "packages/plugins-workflows/src/imednet_workflows/uat/_contracts.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913"}
    ),
    "packages/plugins-workflows/src/imednet_workflows/uat/engine.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915", "PLR0917"}
    ),
    "packages/plugins-workflows/src/imednet_workflows/uat/generator.py": frozenset(
        {"C901", "PLR0911", "PLR0912", "PLR0915"}
    ),
    "packages/plugins-workflows/src/imednet_workflows/uat/inspector.py": frozenset(
        {"C901", "E501", "PLR0912", "PLR0915"}
    ),
    "packages/plugins-workflows/src/imednet_workflows/uat/orchestrator.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/plugins-workflows/src/imednet_workflows/uat/submission.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915", "PLR0917"}
    ),
    "packages/plugins-workflows/src/imednet_workflows/wizard.py": frozenset(
        {"C901", "E501", "PLR0912"}
    ),
    "packages/providers-airflow/src/apache_airflow_providers_imednet/_guards.py": frozenset(
        {"E501"}
    ),
    "packages/providers-airflow/src/apache_airflow_providers_imednet/get_provider_info.py": frozenset(
        {"E501"}
    ),
    "packages/providers-airflow/src/apache_airflow_providers_imednet/hooks/__init__.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0915"}
    ),
    "packages/providers-airflow/src/apache_airflow_providers_imednet/operators/_stream_naming.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/providers-airflow/src/apache_airflow_providers_imednet/operators/export.py": frozenset(
        {"C901", "E501", "PLR0911", "PLR0912", "PLR0913", "PLR0915"}
    ),
    "packages/providers-airflow/src/apache_airflow_providers_imednet/sensors.py": frozenset(
        {"E501"}
    ),
}


def _resolve_ruff_executable(ruff_executable: str | None = None) -> str:
    if ruff_executable:
        return ruff_executable
    sibling = Path(sys.executable).resolve().parent / "ruff"
    if sibling.is_file():
        return str(sibling)
    found = shutil.which("ruff")
    if found:
        return found
    raise FileNotFoundError("Unable to locate ruff executable")


def _collect_active_violations(
    files: Sequence[str],
    *,
    repo_root: Path,
    line_length: int,
    ruff_executable: str,
) -> tuple[dict[str, set[str]], str | None]:
    if not files:
        return {}, None

    cmd = [
        ruff_executable,
        "check",
        "--isolated",
        "--no-cache",
        "--line-length",
        str(line_length),
        "--select",
        ",".join(sorted(RATCHETED_RULES)),
        "--output-format",
        "json",
        *files,
    ]
    completed = subprocess.run(
        cmd,
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode not in (0, 1):
        detail = completed.stderr.strip() or completed.stdout.strip()
        return {}, f"ruff check failed with exit code {completed.returncode}: {detail}"

    try:
        diagnostics = json.loads(completed.stdout or "[]")
    except json.JSONDecodeError as exc:
        return {}, f"Unable to parse ruff JSON output: {exc}"

    resolved_root = repo_root.resolve()
    active: dict[str, set[str]] = defaultdict(set)
    for item in diagnostics:
        code = item.get("code")
        filename = item.get("filename")
        if not isinstance(code, str) or not isinstance(filename, str):
            continue
        if code not in RATCHETED_RULES:
            continue
        rel_path = Path(filename).resolve().relative_to(resolved_root).as_posix()
        active[rel_path].add(code)
    return active, None


def _validate_ruff_config(
    ruff_cfg: Mapping[str, object],
    lint_cfg: Mapping[str, object],
) -> tuple[int, dict[str, set[str]], list[str]]:
    errors: list[str] = []

    raw_line_length = ruff_cfg.get("line-length", 100)
    if (
        not isinstance(raw_line_length, int)
        or isinstance(raw_line_length, bool)
        or raw_line_length <= 0
    ):
        errors.append(f"Invalid [tool.ruff].line-length value: {raw_line_length!r}")
        line_length = 100
    else:
        line_length = raw_line_length

    raw_select = lint_cfg.get("select")
    select_rules: set[str] = (
        {r for r in raw_select if isinstance(r, str)} if isinstance(raw_select, list) else set()
    )
    if "C901" not in select_rules:
        errors.append("Missing required rule 'C901' in [tool.ruff.lint].select")

    raw_ignore = lint_cfg.get("ignore")
    global_ignores: set[str] = (
        {r for r in raw_ignore if isinstance(r, str)} if isinstance(raw_ignore, list) else set()
    )
    forbidden_present = sorted(global_ignores & FORBIDDEN_GLOBAL_IGNORES)
    if forbidden_present:
        errors.append(
            "Forbidden complexity/line-length/dead rules in [tool.ruff.lint].ignore: "
            + ", ".join(forbidden_present)
        )

    per_file_ignores = lint_cfg.get("per-file-ignores", {})
    configured: dict[str, set[str]] = {}
    if not isinstance(per_file_ignores, Mapping):
        errors.append("Missing or invalid [tool.ruff.lint.per-file-ignores] table")
        return line_length, configured, errors

    for pattern, raw_rules in per_file_ignores.items():
        if not isinstance(pattern, str) or not isinstance(raw_rules, list):
            continue
        ratcheted = {r for r in raw_rules if isinstance(r, str)} & RATCHETED_RULES
        if not ratcheted:
            continue
        if pattern.startswith("packages/") and "/tests/" not in pattern:
            if any(ch in pattern for ch in WILDCARD_CHARS):
                errors.append(
                    f"Wildcard package exemption must not ignore ratcheted rules: "
                    f"{pattern} ({sorted(ratcheted)})"
                )
            elif "/src/" not in pattern:
                errors.append(
                    f"Unexpected package exemption outside src/: {pattern} ({sorted(ratcheted)})"
                )
            else:
                configured[pattern] = ratcheted

    return line_length, configured, errors


def check_ruff_baseline(
    *,
    pyproject_path: Path = ROOT / "pyproject.toml",
    repo_root: Path = ROOT,
    allowed_baseline: Mapping[str, frozenset[str]] = ALLOWED_LEGACY_BASELINE,
    ruff_executable: str | None = None,
) -> list[str]:
    """Verify Ruff complexity/line-length config and per-file legacy baseline."""
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    ruff_cfg = data.get("tool", {}).get("ruff", {})
    lint_cfg = ruff_cfg.get("lint", {}) if isinstance(ruff_cfg, Mapping) else {}
    if not isinstance(ruff_cfg, Mapping) or not isinstance(lint_cfg, Mapping):
        return ["Missing [tool.ruff.lint] table in pyproject.toml"]

    line_length, configured, errors = _validate_ruff_config(ruff_cfg, lint_cfg)

    for rel_path, rules in sorted(configured.items()):
        allowed_rules = allowed_baseline.get(rel_path)
        if allowed_rules is None:
            errors.append(
                f"New legacy Ruff complexity/line-length exemption is forbidden: "
                f"{rel_path} ({sorted(rules)})"
            )
            continue
        extra_rules = sorted(rules - allowed_rules)
        if extra_rules:
            errors.append(
                f"New legacy Ruff rule exemption is forbidden for {rel_path}: {extra_rules}"
            )

    existing_files: list[str] = []
    for rel_path in sorted(configured):
        if not (repo_root / rel_path).is_file():
            errors.append(f"Stale Ruff exemption for missing file in pyproject.toml: {rel_path}")
        else:
            existing_files.append(rel_path)

    if existing_files:
        try:
            ruff_bin = _resolve_ruff_executable(ruff_executable)
        except FileNotFoundError as exc:
            errors.append(str(exc))
            return errors

        active, ruff_error = _collect_active_violations(
            existing_files,
            repo_root=repo_root,
            line_length=line_length,
            ruff_executable=ruff_bin,
        )
        if ruff_error is not None:
            errors.append(ruff_error)
            return errors

        for rel_path in existing_files:
            stale = sorted(configured[rel_path] - active.get(rel_path, set()))
            if stale:
                errors.append(
                    f"Stale Ruff complexity/line-length exemption for {rel_path}: {stale} "
                    "(no active violations; remove from [tool.ruff.lint.per-file-ignores])"
                )

    return errors


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify Ruff complexity/line-length gates and ratcheted per-file baseline."
    )
    parser.add_argument(
        "--pyproject",
        type=Path,
        default=ROOT / "pyproject.toml",
        help="Path to the root pyproject.toml to validate.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=ROOT,
        help="Path to the repository root directory.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the Ruff complexity/line-length baseline ratchet check."""
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        errors = check_ruff_baseline(
            pyproject_path=args.pyproject,
            repo_root=args.repo_root,
        )
    except (OSError, tomllib.TOMLDecodeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if errors:
        print("Ruff complexity/line-length baseline ratchet failed:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1

    print("Ruff complexity/line-length baseline ratchet passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
