"""Real Apache Airflow 3.x DAG execution tests for ``ImednetExportOperator``."""

from __future__ import annotations

import json
import textwrap
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from tests.utils.airflow_runtime import (
    isolated_airflow_runtime_env,
    load_dag_from_file,
    reset_airflow_modules_if_stubbed,
)

reset_airflow_modules_if_stubbed()
pytest.importorskip("airflow")


@pytest.fixture
def airflow_runtime_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Initialize an isolated Apache Airflow 3 SQLite metadata DB and DAG bundle directory."""
    with isolated_airflow_runtime_env(tmp_path, monkeypatch) as dags_dir:
        yield dags_dir


def test_imednet_export_operator_incremental_idempotent_in_real_airflow_dag(
    airflow_runtime_env: Path,
    tmp_path: Path,
) -> None:
    """ImednetExportOperator(idempotent=True, incremental=True) uses Variable checkpoints in RuntimeTaskInstance."""
    from imednet_workflows.state_ledger import AirflowStateProvider, StreamExecutionStatus

    out_json = tmp_path / "exported_records.json"
    queries_log = tmp_path / "seen_queries.jsonl"
    dag_file = airflow_runtime_env / "dag_export_incremental.py"

    dag_file.write_text(
        textwrap.dedent(
            f"""
            import json
            import traceback
            from datetime import datetime, timezone
            from pathlib import Path
            import httpx
            import airflow.utils.session as af_session
            from airflow.sdk import DAG
            from apache_airflow_providers_imednet.operators.export import ImednetExportOperator
            from imednet import ImednetSDK

            class MockExportOperator(ImednetExportOperator):
                def _get_sdk(self) -> ImednetSDK:
                    def handler(request: httpx.Request) -> httpx.Response:
                        if request.url.path.endswith("/variables"):
                            return httpx.Response(
                                200,
                                json={{
                                    "data": [
                                        {{
                                            "studyKey": "STUDY_EXPORT",
                                            "variableId": 1,
                                            "variableName": "AGE",
                                            "variableType": "integer",
                                            "label": "Age",
                                            "formId": 10,
                                            "formKey": "DM",
                                            "formName": "Demographics",
                                        }}
                                    ],
                                    "pagination": {{"totalPages": 1}},
                                }},
                            )
                        if request.url.path.endswith("/records"):
                            with Path({str(queries_log)!r}).open("a", encoding="utf-8") as fh:
                                fh.write(json.dumps(dict(request.url.params)) + "\\n")
                            return httpx.Response(
                                200,
                                json={{
                                    "data": [
                                        {{
                                            "studyKey": "STUDY_EXPORT",
                                            "recordId": 101,
                                            "subjectId": 1,
                                            "subjectKey": "SUBJ-1",
                                            "formId": 10,
                                            "formKey": "DM",
                                            "dateCreated": "2026-09-10 12:00:00",
                                            "dateModified": "2026-09-10 15:00:00",
                                            "recordData": {{"AGE": 42}},
                                        }}
                                    ],
                                    "pagination": {{"totalPages": 1}},
                                }},
                            )
                        return httpx.Response(200, json={{"data": [], "pagination": {{"totalPages": 1}}}})

                    return ImednetSDK(
                        api_key="k",
                        security_key="s",
                        base_url="https://edc.trn.imednetapi.com",
                        transport=httpx.MockTransport(handler),
                    )

                def execute(self, context):
                    # Verify RuntimeTaskInstance only accesses Airflow DB via the FastAPI Execution API,
                    # never via direct ORM create_session from imednet / provider / workflow modules.
                    orig_create_session = af_session.create_session
                    def _forbid_direct_orm(*args, **kwargs):
                        stack_files = [frame.filename for frame in traceback.extract_stack()]
                        has_imednet_caller = any(
                            "/packages/" in fn for fn in stack_files
                        )
                        via_execution_api = any(
                            "execution_api" in fn for fn in stack_files
                        )
                        if has_imednet_caller and not via_execution_api:
                            raise AssertionError(
                                "Direct SQLAlchemy session access forbidden inside RuntimeTaskInstance"
                            )
                        return orig_create_session(*args, **kwargs)
                    af_session.create_session = _forbid_direct_orm
                    try:
                        return super().execute(context)
                    finally:
                        af_session.create_session = orig_create_session

            with DAG("dag_export_incremental", start_date=datetime(2026, 1, 1, tzinfo=timezone.utc)) as dag:
                MockExportOperator(
                    task_id="export_records",
                    study_key="STUDY_EXPORT",
                    destination="json",
                    output_path={str(out_json)!r},
                    idempotent=True,
                    incremental=True,
                    quality_gate_enabled=False,
                )
            """
        ),
        encoding="utf-8",
    )

    dag_run1 = load_dag_from_file(dag_file, "dag").test(
        logical_date=datetime(2026, 9, 10, tzinfo=timezone.utc)
    )
    assert str(dag_run1.state) == "success"

    dag_run2 = load_dag_from_file(dag_file, "dag").test(
        logical_date=datetime(2026, 9, 11, tzinfo=timezone.utc)
    )
    assert str(dag_run2.state) == "success"

    seen_params = [
        json.loads(line) for line in queries_log.read_text(encoding="utf-8").strip().splitlines()
    ]
    assert len(seen_params) == 2
    assert "filter" not in seen_params[0]
    assert "dateModified>=" in seen_params[1].get("filter", "")

    dag_obj = load_dag_from_file(dag_file, "dag")
    expected_stream = dag_obj.get_task("export_records")._default_airflow_stream_name("json")
    assert expected_stream.startswith("json_dag_export_incremental_export_records_")
    provider = AirflowStateProvider()
    assert (
        provider.get_last_status("STUDY_EXPORT", expected_stream) == StreamExecutionStatus.SUCCESS
    )
    assert provider.get_last_timestamp("STUDY_EXPORT", expected_stream) == datetime(
        2026, 9, 10, 15, 0, 0, tzinfo=timezone.utc
    )


def test_mapped_expand_kwargs_export_operator_preserves_older_records_across_targets(
    airflow_runtime_env: Path,
    tmp_path: Path,
) -> None:
    """Mapped .partial().expand_kwargs() exports all older Records across distinct target tables."""
    import duckdb

    duck_file = tmp_path / "mapped_forms.duckdb"
    dag_file = airflow_runtime_env / "dag_mapped_multi_target.py"

    dag_file.write_text(
        textwrap.dedent(
            f"""
            from datetime import datetime, timezone
            import httpx
            from airflow.sdk import DAG
            from apache_airflow_providers_imednet.operators.export import ImednetExportOperator
            from imednet import ImednetSDK

            class MockMappedExportOperator(ImednetExportOperator):
                def _get_sdk(self) -> ImednetSDK:
                    def handler(request: httpx.Request) -> httpx.Response:
                        if request.url.path.endswith("/variables"):
                            return httpx.Response(
                                200,
                                json={{
                                    "data": [
                                        {{
                                            "studyKey": "STUDY_MAPPED",
                                            "variableId": 1,
                                            "variableName": "VAL",
                                            "variableType": "text",
                                            "label": "Val",
                                            "formId": 10,
                                            "formKey": "DM",
                                            "formName": "Demographics",
                                        }},
                                        {{
                                            "studyKey": "STUDY_MAPPED",
                                            "variableId": 2,
                                            "variableName": "AE_TERM",
                                            "variableType": "text",
                                            "label": "AE Term",
                                            "formId": 20,
                                            "formKey": "AE",
                                            "formName": "Adverse Events",
                                        }},
                                    ],
                                    "pagination": {{"totalPages": 1}},
                                }},
                            )
                        if request.url.path.endswith("/records"):
                            flt = request.url.params.get("filter", "")
                            all_recs = [
                                {{
                                    "studyKey": "STUDY_MAPPED",
                                    "recordId": 1,
                                    "subjectId": 1,
                                    "subjectKey": "S1",
                                    "formId": 10,
                                    "formKey": "DM",
                                    "dateCreated": "2026-09-10 10:00:00",
                                    "dateModified": "2026-09-10 15:00:00",
                                    "recordData": {{"VAL": "dm_new"}},
                                }},
                                {{
                                    "studyKey": "STUDY_MAPPED",
                                    "recordId": 2,
                                    "subjectId": 1,
                                    "subjectKey": "S1",
                                    "formId": 20,
                                    "formKey": "AE",
                                    "dateCreated": "2026-07-01 08:00:00",
                                    "dateModified": "2026-07-01 09:00:00",
                                    "recordData": {{"AE_TERM": "headache_old"}},
                                }},
                            ]
                            matched = []
                            for r in all_recs:
                                if "formKey==DM" in flt and r["formKey"] != "DM":
                                    continue
                                if "formKey==AE" in flt and r["formKey"] != "AE":
                                    continue
                                if "dateModified>=2026-09-10" in flt and r["dateModified"] < "2026-09-10":
                                    continue
                                matched.append(r)
                            return httpx.Response(
                                200,
                                json={{"data": matched, "pagination": {{"totalPages": 1}}}},
                            )
                        return httpx.Response(200, json={{"data": [], "pagination": {{"totalPages": 1}}}})

                    return ImednetSDK(
                        api_key="k",
                        security_key="s",
                        base_url="https://edc.trn.imednetapi.com",
                        transport=httpx.MockTransport(handler),
                    )

            with DAG("dag_mapped_multi_target", start_date=datetime(2026, 1, 1, tzinfo=timezone.utc)) as dag:
                MockMappedExportOperator.partial(
                    task_id="export_form_subset",
                    study_key="STUDY_MAPPED",
                    destination="duckdb",
                    output_path={str(duck_file)!r},
                    idempotent=True,
                    incremental=True,
                    quality_gate_enabled=False,
                    mask_phi=False,
                ).expand_kwargs(
                    [
                        {{
                            "record_filter": {{"form_key": "DM"}},
                            "export_kwargs": {{"table_name": "dm_records"}},
                        }},
                        {{
                            "record_filter": {{"form_key": "AE"}},
                            "export_kwargs": {{"table_name": "ae_records"}},
                        }},
                    ]
                )
            """
        ),
        encoding="utf-8",
    )

    dag_run = load_dag_from_file(dag_file, "dag").test(
        logical_date=datetime(2026, 9, 12, tzinfo=timezone.utc)
    )
    assert str(dag_run.state) == "success"

    with duckdb.connect(str(duck_file), read_only=True) as con:
        dm_rows = con.execute("SELECT COUNT(*) FROM dm_records").fetchone()
        ae_rows = con.execute("SELECT COUNT(*) FROM ae_records").fetchone()
    assert dm_rows is not None and dm_rows[0] == 1
    assert ae_rows is not None and ae_rows[0] == 1
