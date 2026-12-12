"""Real Apache Airflow 3.x execution tests for ``AirflowStateProvider``."""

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

_load_dag_from_file = load_dag_from_file


@pytest.fixture
def airflow_runtime_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Initialize an isolated Apache Airflow 3 SQLite metadata DB and DAG bundle directory."""
    with isolated_airflow_runtime_env(tmp_path, monkeypatch) as dags_dir:
        yield dags_dir


def test_airflow_state_provider_real_variable_lifecycle_and_runtime_task(
    airflow_runtime_env: Path,
    tmp_path: Path,
) -> None:
    """Verify all 5 AirflowStateProvider methods outside and inside RuntimeTaskInstance."""
    from imednet_workflows.state_ledger import (
        AirflowStateProvider,
        InvalidStateTransitionError,
        StreamExecutionStatus,
    )

    provider = AirflowStateProvider(variable_prefix="imednet_real_state")
    t1 = datetime(2026, 6, 1, 10, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 6, 2, 12, 30, 0, tzinfo=timezone.utc)

    # 1. Verify out-of-task Variable operations (CLI / inspection path)
    assert provider.get_last_timestamp("STUDY:TRN_01", "records") is None
    assert provider.get_last_status("STUDY:TRN_01", "records") is None

    provider.set_last_timestamp(
        "STUDY:TRN_01",
        "records",
        t1,
        records_processed=15,
        metadata={"source": "seed"},
    )
    provider.set_last_timestamp(
        "STUDY:TRN_01",
        "queries",
        t1,
        records_processed=4,
    )
    assert provider.get_last_timestamp("STUDY:TRN_01", "records") == t1
    assert provider.get_last_status("STUDY:TRN_01", "records") == StreamExecutionStatus.SUCCESS

    # Enforce state transition validation when force=False
    provider.set_last_timestamp(
        "STUDY_LOCK",
        "records",
        t1,
        status=StreamExecutionStatus.RUNNING,
    )
    with pytest.raises(InvalidStateTransitionError):
        provider.set_last_timestamp(
            "STUDY_LOCK",
            "records",
            t2,
            status=StreamExecutionStatus.RUNNING,
        )
    assert provider.delete_entry("STUDY_LOCK", "records") is True
    assert provider.delete_entry("STUDY_LOCK", "records") is False

    # 2. Execute inside a real Airflow 3 RuntimeTaskInstance (SUPERVISOR_COMMS + airflow.sdk.Variable)
    report_file = tmp_path / "runtime_report.json"
    dag_file = airflow_runtime_env / "dag_state_lifecycle.py"
    dag_file.write_text(
        textwrap.dedent(
            f"""
            import json
            from datetime import datetime, timezone
            from pathlib import Path
            from airflow.sdk import DAG, task
            from imednet_workflows.state_ledger import AirflowStateProvider, StreamExecutionStatus

            with DAG("dag_state_lifecycle", start_date=datetime(2026, 1, 1, tzinfo=timezone.utc)) as dag:
                @task
                def exercise_provider() -> None:
                    p = AirflowStateProvider(variable_prefix="imednet_real_state")
                    assert p._has_active_task_sdk_comms() is True
                    prior = p.get_last_timestamp("STUDY:TRN_01", "records")
                    with p.transaction("STUDY:TRN_01", "records") as tx:
                        assert tx["last_timestamp"] == prior
                        tx["new_timestamp"] = datetime(2026, 6, 2, 12, 30, 0, tzinfo=timezone.utc)
                        tx["records_processed"] = 28
                        tx["metadata"] = {{"run": "runtime_ti"}}

                    ledger = p.read_state()
                    deleted_queries = p.delete_entry("STUDY:TRN_01", "queries")
                    after_stream_delete = p.read_state()
                    Path({str(report_file)!r}).write_text(
                        json.dumps({{
                            "studies": list(ledger.studies.keys()),
                            "records_processed": ledger.studies["STUDY:TRN_01"].streams["records"].records_processed,
                            "deleted_queries": deleted_queries,
                            "remaining_streams": list(after_stream_delete.studies["STUDY:TRN_01"].streams.keys()),
                            "status": p.get_last_status("STUDY:TRN_01", "records").value,
                        }})
                    )

                exercise_provider()
            """
        ),
        encoding="utf-8",
    )

    dag = _load_dag_from_file(dag_file, "dag")
    dag_run = dag.test()
    assert str(dag_run.state) == "success"

    report = json.loads(report_file.read_text(encoding="utf-8"))
    assert report["studies"] == ["STUDY:TRN_01"]
    assert report["records_processed"] == 28
    assert report["deleted_queries"] is True
    assert report["remaining_streams"] == ["records"]
    assert report["status"] == StreamExecutionStatus.SUCCESS.value

    assert provider.get_last_timestamp("STUDY:TRN_01", "records") == t2
    assert provider.delete_entry("STUDY:TRN_01") is True
    assert provider.delete_entry("STUDY:TRN_01") is False
    assert provider.read_state().studies == {}


def test_airflow_dynamic_mapping_order_changes_preserve_study_checkpoints(
    airflow_runtime_env: Path,
    tmp_path: Path,
) -> None:
    """Dynamic task mapping order changes never cross-contaminate per-Study Variable checkpoints."""
    from imednet_workflows.state_ledger import AirflowStateProvider

    order_file = tmp_path / "study_order.json"
    observed_file = tmp_path / "observed_watermarks.jsonl"
    dag_file = airflow_runtime_env / "dag_mapped_checkpoints.py"

    dag_file.write_text(
        textwrap.dedent(
            f"""
            import json
            from datetime import datetime, timezone
            from pathlib import Path
            from airflow.sdk import DAG, task
            from imednet_workflows.state_ledger import AirflowStateProvider

            WATERMARKS = {{
                "STUDY_ALPHA": "2026-07-01T09:00:00+00:00",
                "STUDY_BETA": "2026-08-15T18:45:00+00:00",
            }}

            with DAG("dag_mapped_checkpoints", start_date=datetime(2026, 1, 1, tzinfo=timezone.utc)) as dag:
                @task
                def discover_studies() -> list[dict[str, str]]:
                    studies = json.loads(Path({str(order_file)!r}).read_text(encoding="utf-8"))
                    return [{{"study_key": sk}} for sk in studies]

                @task
                def sync_study(study_key: str) -> None:
                    provider = AirflowStateProvider(variable_prefix="imednet_mapped_state")
                    with provider.transaction(study_key, "records") as tx:
                        prior = tx["last_timestamp"].isoformat() if tx["last_timestamp"] else None
                        with Path({str(observed_file)!r}).open("a", encoding="utf-8") as fh:
                            fh.write(json.dumps({{"study_key": study_key, "prior": prior}}) + "\\n")
                        tx["new_timestamp"] = datetime.fromisoformat(WATERMARKS[study_key])
                        tx["records_processed"] = 10

                sync_study.expand_kwargs(discover_studies())
            """
        ),
        encoding="utf-8",
    )

    # Run 1: ["STUDY_ALPHA", "STUDY_BETA"] -> map_index 0 is ALPHA, map_index 1 is BETA
    order_file.write_text(json.dumps(["STUDY_ALPHA", "STUDY_BETA"]), encoding="utf-8")
    dag_run1 = _load_dag_from_file(dag_file, "dag").test(
        logical_date=datetime(2026, 9, 1, tzinfo=timezone.utc)
    )
    assert str(dag_run1.state) == "success"

    # Run 2: Reverse order ["STUDY_BETA", "STUDY_ALPHA"] -> map_index 0 is BETA, map_index 1 is ALPHA
    order_file.write_text(json.dumps(["STUDY_BETA", "STUDY_ALPHA"]), encoding="utf-8")
    dag_run2 = _load_dag_from_file(dag_file, "dag").test(
        logical_date=datetime(2026, 9, 2, tzinfo=timezone.utc)
    )
    assert str(dag_run2.state) == "success"

    events = [
        json.loads(line) for line in observed_file.read_text(encoding="utf-8").strip().splitlines()
    ]
    assert len(events) == 4
    run2_events = {item["study_key"]: item["prior"] for item in events[2:]}
    assert run2_events == {
        "STUDY_BETA": "2026-08-15T18:45:00+00:00",
        "STUDY_ALPHA": "2026-07-01T09:00:00+00:00",
    }

    provider = AirflowStateProvider(variable_prefix="imednet_mapped_state")
    assert provider.get_last_timestamp("STUDY_ALPHA", "records") == datetime(
        2026, 7, 1, 9, 0, tzinfo=timezone.utc
    )
    assert provider.get_last_timestamp("STUDY_BETA", "records") == datetime(
        2026, 8, 15, 18, 45, tzinfo=timezone.utc
    )


def test_airflow_task_timeout_base_exception_rolls_back_and_retries(
    airflow_runtime_env: Path,
    tmp_path: Path,
) -> None:
    """AirflowTaskTimeout (BaseException) rolls RUNNING back to FAILED so retry succeeds."""
    from airflow.sdk.exceptions import AirflowTaskTimeout

    from imednet_workflows.state_ledger import AirflowStateProvider, StreamExecutionStatus

    assert issubclass(AirflowTaskTimeout, BaseException)
    assert not issubclass(AirflowTaskTimeout, Exception)

    provider = AirflowStateProvider(variable_prefix="imednet_timeout_state")
    prior_ts = datetime(2026, 4, 1, 0, 0, 0, tzinfo=timezone.utc)
    provider.set_last_timestamp("STUDY_TIMEOUT", "records", prior_ts, records_processed=5)

    flag_file = tmp_path / "should_timeout.json"
    dag_file = airflow_runtime_env / "dag_timeout_rollback.py"
    dag_file.write_text(
        textwrap.dedent(
            f"""
            import json
            from datetime import datetime, timezone
            from pathlib import Path
            from airflow.sdk import DAG, task
            from airflow.sdk.exceptions import AirflowTaskTimeout
            from imednet_workflows.state_ledger import AirflowStateProvider

            with DAG("dag_timeout_rollback", start_date=datetime(2026, 1, 1, tzinfo=timezone.utc)) as dag:
                @task
                def export_with_timeout() -> None:
                    provider = AirflowStateProvider(variable_prefix="imednet_timeout_state")
                    should_timeout = json.loads(Path({str(flag_file)!r}).read_text(encoding="utf-8"))
                    with provider.transaction("STUDY_TIMEOUT", "records") as tx:
                        tx["new_timestamp"] = datetime(2026, 4, 2, 0, 0, 0, tzinfo=timezone.utc)
                        tx["records_processed"] = 50
                        if should_timeout:
                            raise AirflowTaskTimeout("Execution timed out after 30m")

                export_with_timeout()
            """
        ),
        encoding="utf-8",
    )

    # Attempt 1: Task times out with AirflowTaskTimeout (BaseException)
    flag_file.write_text("true", encoding="utf-8")
    dag_run1 = _load_dag_from_file(dag_file, "dag").test(
        logical_date=datetime(2026, 4, 2, tzinfo=timezone.utc)
    )
    assert str(dag_run1.state) == "failed"
    assert provider.get_last_status("STUDY_TIMEOUT", "records") == StreamExecutionStatus.FAILED
    assert provider.get_last_timestamp("STUDY_TIMEOUT", "records") == prior_ts

    # Attempt 2: Retry succeeds cleanly (FAILED -> RUNNING -> SUCCESS) without wedging on RUNNING
    flag_file.write_text("false", encoding="utf-8")
    dag_run2 = _load_dag_from_file(dag_file, "dag").test(
        logical_date=datetime(2026, 4, 3, tzinfo=timezone.utc)
    )
    assert str(dag_run2.state) == "success"
    assert provider.get_last_status("STUDY_TIMEOUT", "records") == StreamExecutionStatus.SUCCESS
    assert provider.get_last_timestamp("STUDY_TIMEOUT", "records") == datetime(
        2026, 4, 2, 0, 0, 0, tzinfo=timezone.utc
    )


def test_airflow_state_provider_redacts_sensitive_error_and_metadata(
    airflow_runtime_env: Path,
) -> None:
    """AirflowStateProvider redacts URI credentials and secret tokens before writing Variables."""
    _ = airflow_runtime_env
    from imednet_workflows.state_ledger import AirflowStateProvider, StreamExecutionStatus

    provider = AirflowStateProvider()
    provider.set_last_timestamp(
        study_key="STUDY_REDACT",
        stream_name="records",
        timestamp=datetime(2026, 9, 12, 10, 0, 0, tzinfo=timezone.utc),
        status=StreamExecutionStatus.FAILED,
        error_message=(
            "Export failed for postgresql://loader:RAW_DB_PASS@db.internal:5432/edc "  # pragma: allowlist secret
            "with api_key=RAW_API_SECRET"  # pragma: allowlist secret
        ),
        metadata={
            "target": "edc",
            "password": "RAW_META_SECRET",  # pragma: allowlist secret
        },
        force=True,
    )

    stream_state = provider.read_state().studies["STUDY_REDACT"].streams["records"]
    assert stream_state.error_message is not None
    assert "RAW_DB_PASS" not in stream_state.error_message
    assert "RAW_API_SECRET" not in stream_state.error_message
    assert "RAW_META_SECRET" not in json.dumps(stream_state.metadata)
    assert stream_state.metadata["target"] == "edc"


def test_50_form_export_runtime_comms_orm_sql_budgets_and_legacy_migration(
    airflow_runtime_env: Path,
    tmp_path: Path,
) -> None:
    """Verify 50-form export_to_sql_by_form RPC/SQL budgets, 250-stream read_state, 1-DELETE reset, and legacy migration."""
    from airflow import settings
    from airflow.models.variable import Variable as ModelVariable
    from sqlalchemy import event

    from imednet.integrations.export import export_to_sql_by_form
    from imednet_workflows.state_ledger import AirflowStateProvider, StreamExecutionStatus

    # 1. RuntimeTaskInstance: 50-form export_to_sql_by_form executes 1 GetVariable and 2 PutVariable calls
    comms_report = tmp_path / "comms_50_forms.json"
    rt_sqlite = tmp_path / "rt_50_forms.sqlite"
    provider_rt = AirflowStateProvider(variable_prefix="imednet_50f_rt")
    seed_ts = datetime(2026, 9, 1, 0, 0, tzinfo=timezone.utc)
    with provider_rt.batch_transaction(
        "STUDY_50_RT", [f"sql_F{i:02d}" for i in range(1, 51)]
    ) as seed_tx:
        for i in range(1, 51):
            seed_tx[f"sql_F{i:02d}"]["new_timestamp"] = seed_ts

    dag_file = airflow_runtime_env / "dag_50_form_comms.py"
    dag_file.write_text(
        textwrap.dedent(
            f"""
            import json
            import traceback
            from pathlib import Path
            import httpx
            import airflow.utils.session as af_session
            from airflow.sdk import DAG, task
            from airflow.sdk.execution_time import task_runner
            from imednet import ImednetSDK
            from imednet.integrations.export import export_to_sql_by_form
            from imednet_workflows.state_ledger import AirflowStateProvider
            from datetime import datetime, timezone

            with DAG("dag_50_form_comms", start_date=datetime(2026, 1, 1, tzinfo=timezone.utc)) as dag:
                @task
                def run_50_form_export() -> None:
                    forms_payload = [
                        {{"studyKey": "STUDY_50_RT", "formId": i, "formKey": f"F{{i:02d}}", "formName": f"Form {{i}}"}}
                        for i in range(1, 51)
                    ]
                    vars_payload = [
                        {{
                            "studyKey": "STUDY_50_RT",
                            "variableId": i,
                            "variableName": f"V_{{i:02d}}",
                            "variableType": "integer",
                            "label": f"Var {{i}}",
                            "formId": i,
                            "formKey": f"F{{i:02d}}",
                            "formName": f"Form {{i}}",
                        }}
                        for i in range(1, 51)
                    ]
                    recs_payload = [
                        {{
                            "studyKey": "STUDY_50_RT",
                            "recordId": 1000 + i,
                            "subjectId": 1,
                            "subjectKey": "SUBJ-1",
                            "formId": i,
                            "formKey": f"F{{i:02d}}",
                            "dateCreated": "2026-09-05 10:00:00",
                            "dateModified": "2026-09-05 12:00:00",
                            "recordData": {{f"V_{{i:02d}}": i}},
                        }}
                        for i in range(1, 51)
                    ]

                    def handler(request: httpx.Request) -> httpx.Response:
                        if request.url.path.endswith("/forms"):
                            return httpx.Response(200, json={{"data": forms_payload, "pagination": {{"totalPages": 1}}}})
                        if request.url.path.endswith("/variables"):
                            return httpx.Response(200, json={{"data": vars_payload, "pagination": {{"totalPages": 1}}}})
                        if request.url.path.endswith("/records"):
                            return httpx.Response(200, json={{"data": recs_payload, "pagination": {{"totalPages": 1}}}})
                        return httpx.Response(200, json={{"data": [], "pagination": {{"totalPages": 1}}}})

                    sdk = ImednetSDK(
                        api_key="k",
                        security_key="s",
                        base_url="https://edc.trn.imednetapi.com",
                        transport=httpx.MockTransport(handler),
                    )

                    seen_msgs: list[str] = []
                    orig_comms = task_runner.SUPERVISOR_COMMS

                    class _CommsSpy:
                        def __init__(self, inner):
                            self._inner = inner

                        def send(self, msg, *args, **kwargs):
                            msg_name = type(msg).__name__
                            if "Variable" in msg_name:
                                seen_msgs.append(msg_name)
                            return self._inner.send(msg, *args, **kwargs)

                        def __getattr__(self, name):
                            return getattr(self._inner, name)

                    orig_create_session = af_session.create_session
                    def _forbid_direct_orm(*args, **kwargs):
                        stack_files = [frame.filename for frame in traceback.extract_stack()]
                        if any("/packages/" in fn for fn in stack_files) and not any(
                            "execution_api" in fn for fn in stack_files
                        ):
                            raise AssertionError("Direct ORM forbidden inside RuntimeTaskInstance")
                        return orig_create_session(*args, **kwargs)

                    task_runner.SUPERVISOR_COMMS = _CommsSpy(orig_comms)
                    af_session.create_session = _forbid_direct_orm
                    try:
                        export_to_sql_by_form(
                            sdk,
                            "STUDY_50_RT",
                            f"sqlite:///{str(rt_sqlite)}",
                            incremental=True,
                            quality_gate_enabled=False,
                            mask_phi=False,
                            state_provider=AirflowStateProvider(variable_prefix="imednet_50f_rt"),
                        )
                    finally:
                        task_runner.SUPERVISOR_COMMS = orig_comms
                        af_session.create_session = orig_create_session

                    Path({str(comms_report)!r}).write_text(json.dumps(seen_msgs), encoding="utf-8")

                run_50_form_export()
            """
        ),
        encoding="utf-8",
    )

    dag_run = _load_dag_from_file(dag_file, "dag").test(
        logical_date=datetime(2026, 9, 5, tzinfo=timezone.utc)
    )
    assert str(dag_run.state) == "success"
    seen_rt_msgs = json.loads(comms_report.read_text(encoding="utf-8"))
    assert seen_rt_msgs == ["GetVariable", "PutVariable", "GetVariable", "PutVariable"]
    rt_state = provider_rt.read_state()
    assert len(rt_state.studies["STUDY_50_RT"].streams) == 50
    assert provider_rt.get_last_timestamp("STUDY_50_RT", "sql_F50") == datetime(
        2026, 9, 5, 12, 0, tzinfo=timezone.utc
    )

    # 2. ORM mode: 50-form export_to_sql_by_form executes <= 3 SQL statements and <= 2 session commits
    import httpx

    from imednet import ImednetSDK

    forms_orm = [
        {"studyKey": "STUDY_50_ORM", "formId": i, "formKey": f"F{i:02d}", "formName": f"Form {i}"}
        for i in range(1, 51)
    ]
    vars_orm = [
        {
            "studyKey": "STUDY_50_ORM",
            "variableId": i,
            "variableName": f"V_{i:02d}",
            "variableType": "integer",
            "label": f"Var {i}",
            "formId": i,
            "formKey": f"F{i:02d}",
            "formName": f"Form {i}",
        }
        for i in range(1, 51)
    ]
    recs_orm = [
        {
            "studyKey": "STUDY_50_ORM",
            "recordId": 2000 + i,
            "subjectId": 1,
            "subjectKey": "SUBJ-1",
            "formId": i,
            "formKey": f"F{i:02d}",
            "dateCreated": "2026-09-06 10:00:00",
            "dateModified": "2026-09-06 14:00:00",
            "recordData": {f"V_{i:02d}": i},
        }
        for i in range(1, 51)
    ]

    def _orm_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/forms"):
            return httpx.Response(200, json={"data": forms_orm, "pagination": {"totalPages": 1}})
        if request.url.path.endswith("/variables"):
            return httpx.Response(200, json={"data": vars_orm, "pagination": {"totalPages": 1}})
        if request.url.path.endswith("/records"):
            return httpx.Response(200, json={"data": recs_orm, "pagination": {"totalPages": 1}})
        return httpx.Response(200, json={"data": [], "pagination": {"totalPages": 1}})

    orm_sdk = ImednetSDK(
        api_key="k",
        security_key="s",
        base_url="https://edc.trn.imednetapi.com",
        transport=httpx.MockTransport(_orm_handler),
    )
    provider_orm = AirflowStateProvider(variable_prefix="imednet_orm_bench")
    orm_sqlite = tmp_path / "orm_50_forms.sqlite"

    airflow_sql_statements: list[str] = []
    airflow_commits: list[int] = []

    def _on_before_cursor(conn, cursor, statement, parameters, context, executemany) -> None:  # type: ignore[no-untyped-def]
        _ = (conn, cursor, parameters, context, executemany)
        airflow_sql_statements.append(str(statement).strip())

    def _on_after_commit(session: Any) -> None:
        _ = session
        airflow_commits.append(1)

    assert settings.engine is not None
    event.listen(settings.engine, "before_cursor_execute", _on_before_cursor)
    event.listen(settings.Session, "after_commit", _on_after_commit)
    try:
        export_to_sql_by_form(
            orm_sdk,
            "STUDY_50_ORM",
            f"sqlite:///{orm_sqlite}",
            incremental=True,
            quality_gate_enabled=False,
            mask_phi=False,
            state_provider=provider_orm,
        )
        assert len(airflow_sql_statements) <= 3
        assert len(airflow_commits) <= 2

        # 3. 250 streams across 5 studies in ORM read_state -> 1 SQL SELECT, 0 commits, autoescape=True
        for s_idx in range(2, 6):
            with provider_orm.batch_transaction(
                f"STUDY_50_ORM_{s_idx}", [f"sql_F{i:02d}" for i in range(1, 51)]
            ) as btx:
                for i in range(1, 51):
                    btx[f"sql_F{i:02d}"]["new_timestamp"] = seed_ts
        # Decoy matching wildcard '_' if autoescape=True were missing on 'imednet_orm_bench:'
        ModelVariable.set(
            "imednetXormXbench:DECOY",
            {"study_key": "DECOY", "streams": {"s": {"status": "success"}}},
            serialize_json=True,
        )

        airflow_sql_statements.clear()
        airflow_commits.clear()
        orm_ledger = provider_orm.read_state()
        select_stmts = [s for s in airflow_sql_statements if s.upper().startswith("SELECT")]
        assert len(select_stmts) == 1
        assert len(airflow_sql_statements) == 1
        assert len(airflow_commits) == 0
        assert len(orm_ledger.studies) == 5
        assert "DECOY" not in orm_ledger.studies
        assert sum(len(s.streams) for s in orm_ledger.studies.values()) == 250

        # 4. ORM delete_entry(study_key) -> 1 SQL DELETE statement while preserving sibling studies
        ModelVariable.set(
            "imednet_orm_bench:STUDY_50XORM:decoy_stream",
            {"study_key": "STUDY_50XORM", "stream_name": "decoy_stream", "status": "success"},
            serialize_json=True,
        )
        airflow_sql_statements.clear()
        assert provider_orm.delete_entry("STUDY_50_ORM") is True
        delete_stmts = [s for s in airflow_sql_statements if s.upper().startswith("DELETE")]
        assert len(delete_stmts) == 1
        assert len(airflow_sql_statements) == 1
        assert "STUDY_50_ORM_2" in provider_orm.read_state().studies
        assert (
            ModelVariable.get("imednet_orm_bench:STUDY_50XORM:decoy_stream", default_var=None)
            is not None
        )

        # 5. ORM legacy per-stream keys load on read and consolidate + delete legacy rows on next write
        legacy_provider = AirflowStateProvider(variable_prefix="imednet_legacy_orm")
        ModelVariable.set(
            "imednet_legacy_orm:ST_UPG:sql_DM",
            {
                "study_key": "ST_UPG",
                "stream_name": "sql_DM",
                "last_timestamp": "2026-08-01T00:00:00+00:00",
                "records_processed": 9,
                "status": "success",
            },
            serialize_json=True,
        )
        ModelVariable.set(
            "imednet_legacy_orm:ST_UPG:sql_AE",
            {
                "study_key": "ST_UPG",
                "stream_name": "sql_AE",
                "last_timestamp": "2026-08-02T00:00:00+00:00",
                "records_processed": 4,
                "status": "success",
            },
            serialize_json=True,
        )
        assert legacy_provider.get_last_timestamp("ST_UPG", "sql_AE") == datetime(
            2026, 8, 2, 0, 0, tzinfo=timezone.utc
        )
        with legacy_provider.batch_transaction("ST_UPG", ["sql_DM", "sql_AE"]) as upg_tx:
            assert upg_tx["sql_DM"]["last_timestamp"] == datetime(
                2026, 8, 1, 0, 0, tzinfo=timezone.utc
            )
            upg_tx["sql_DM"]["new_timestamp"] = datetime(2026, 8, 10, 0, 0, tzinfo=timezone.utc)

        assert ModelVariable.get("imednet_legacy_orm:ST_UPG:sql_DM", default_var=None) is None
        assert ModelVariable.get("imednet_legacy_orm:ST_UPG:sql_AE", default_var=None) is None
        consolidated_upg = ModelVariable.get(
            "imednet_legacy_orm:ST_UPG", default_var=None, deserialize_json=True
        )
        assert set(consolidated_upg["streams"]) == {"sql_DM", "sql_AE"}
        assert legacy_provider.get_last_status("ST_UPG", "sql_DM") == StreamExecutionStatus.SUCCESS
    finally:
        event.remove(settings.engine, "before_cursor_execute", _on_before_cursor)
        event.remove(settings.Session, "after_commit", _on_after_commit)


def test_airflow_orm_and_runtime_optimistic_cas_and_wildcard_delete_isolation(
    airflow_runtime_env: Path,
    tmp_path: Path,
) -> None:
    """Concurrent transactions enforce CAS/lease_token + monotonic watermarks and delete_entry isolates STUDY_1."""
    import threading
    import time

    from airflow.models.variable import Variable as ModelVariable

    from imednet_workflows.state_ledger import (
        AirflowStateProvider,
        InvalidStateTransitionError,
        StreamExecutionStatus,
    )

    provider = AirflowStateProvider(variable_prefix="imednet_cas_test")
    t_initial = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)
    t_older = datetime(2026, 9, 1, 8, 0, tzinfo=timezone.utc)
    t_newer = datetime(2026, 9, 15, 16, 30, tzinfo=timezone.utc)

    provider.set_last_timestamp("STUDY_CAS", "records", t_initial, records_processed=5)

    # 1. Two concurrent ORM transaction callers on one (study_key, stream_name):
    # exactly one wins and one raises InvalidStateTransitionError; watermark never regresses.
    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def _worker(proposed_ts: datetime) -> None:
        try:
            barrier.wait(timeout=5.0)
            with provider.transaction("STUDY_CAS", "records") as tx:
                time.sleep(0.05)
                tx["new_timestamp"] = proposed_ts
                tx["records_processed"] = 11
            with lock:
                outcomes.append("committed")
        except InvalidStateTransitionError as exc:
            with lock:
                errors.append(exc)

    t_a = threading.Thread(target=_worker, args=(t_older,))
    t_b = threading.Thread(target=_worker, args=(t_newer,))
    t_a.start()
    t_b.start()
    t_a.join(timeout=10.0)
    t_b.join(timeout=10.0)

    assert outcomes == ["committed"]
    assert len(errors) == 1
    assert isinstance(errors[0], InvalidStateTransitionError)
    final_ts = provider.get_last_timestamp("STUDY_CAS", "records")
    assert final_ts is not None and final_ts >= t_initial
    assert provider.get_last_status("STUDY_CAS", "records") == StreamExecutionStatus.SUCCESS

    # Explicitly verify monotonic clamp on older timestamp in ORM transaction
    with provider.transaction("STUDY_CAS", "records") as tx_monotonic:
        tx_monotonic["new_timestamp"] = t_older
    assert provider.get_last_timestamp("STUDY_CAS", "records") == final_ts

    # Two concurrent ORM transactions on distinct streams of the same Study both succeed via CAS retry
    sibling_barrier = threading.Barrier(2)
    sibling_ok: list[str] = []

    def _sibling_worker(s_name: str) -> None:
        sibling_barrier.wait(timeout=5.0)
        with provider.transaction("STUDY_CAS", s_name) as tx:
            time.sleep(0.02)
            tx["new_timestamp"] = t_newer
            tx["records_processed"] = 3
        with lock:
            sibling_ok.append(s_name)

    s_a = threading.Thread(target=_sibling_worker, args=("form_dm",))
    s_b = threading.Thread(target=_sibling_worker, args=("form_ae",))
    s_a.start()
    s_b.start()
    s_a.join(timeout=10.0)
    s_b.join(timeout=10.0)
    assert sorted(sibling_ok) == ["form_ae", "form_dm"]
    assert provider.get_last_timestamp("STUDY_CAS", "form_dm") == t_newer
    assert provider.get_last_timestamp("STUDY_CAS", "form_ae") == t_newer

    # 2. Wildcard delete isolation outside RuntimeTaskInstance (ORM)
    provider.set_last_timestamp("STUDY_1", "records", t_initial)
    provider.set_last_timestamp("STUDYA1", "records", t_initial)
    provider.set_last_timestamp("STUDY%1", "records", t_initial)
    ModelVariable.set(
        "imednet_cas_test:STUDY%1:raw_leg",
        {
            "study_key": "STUDY%1",
            "stream_name": "raw_leg",
            "last_timestamp": t_initial.isoformat(),
            "status": "success",
        },
        serialize_json=True,
    )
    assert provider.delete_entry("STUDY_1") is True
    assert provider.get_last_timestamp("STUDY_1", "records") is None
    assert provider.get_last_timestamp("STUDYA1", "records") == t_initial
    assert provider.get_last_timestamp("STUDY%1", "records") == t_initial
    assert ModelVariable.get("imednet_cas_test:STUDY%1:raw_leg", default_var=None) is not None

    # 3. Inside RuntimeTaskInstance: lease_token verification, monotonic watermark, and STUDY_1 delete isolation
    rt_report = tmp_path / "rt_cas_and_delete.json"
    dag_file = airflow_runtime_env / "dag_rt_cas_and_delete.py"
    provider.set_last_timestamp("STUDY_1", "records", t_initial)

    dag_file.write_text(
        textwrap.dedent(
            f"""
            import json
            from datetime import datetime, timezone
            from pathlib import Path
            from airflow.sdk import DAG, Variable as SdkVariable, task
            from imednet_workflows.state_ledger import (
                AirflowStateProvider,
                InvalidStateTransitionError,
            )

            with DAG("dag_rt_cas_and_delete", start_date=datetime(2026, 1, 1, tzinfo=timezone.utc)) as dag:
                @task
                def verify_runtime_cas_and_delete() -> None:
                    prov = AirflowStateProvider(variable_prefix="imednet_cas_test")
                    t_old = datetime(2026, 8, 1, 0, 0, tzinfo=timezone.utc)
                    t_hi = datetime(2026, 9, 20, 12, 0, tzinfo=timezone.utc)

                    with prov.transaction("STUDY_RT_CAS", "records") as tx1:
                        var_key = prov._get_study_variable_key("STUDY_RT_CAS")
                        persisted = SdkVariable.get(var_key, deserialize_json=True)
                        lease_tok = persisted["streams"]["records"].get("lease_token")
                        assert isinstance(lease_tok, str) and len(lease_tok) >= 16
                        conflict_raised = False
                        try:
                            with prov.transaction("STUDY_RT_CAS", "records"):
                                pass
                        except InvalidStateTransitionError:
                            conflict_raised = True
                        assert conflict_raised is True
                        tx1["new_timestamp"] = t_hi

                    # Attempt to regress watermark to t_old inside RuntimeTaskInstance
                    with prov.transaction("STUDY_RT_CAS", "records") as tx2:
                        tx2["new_timestamp"] = t_old

                    deleted_s1 = prov.delete_entry("STUDY_1")
                    Path({str(rt_report)!r}).write_text(
                        json.dumps(
                            {{
                                "rt_ts": prov.get_last_timestamp("STUDY_RT_CAS", "records").isoformat(),
                                "deleted_s1": deleted_s1,
                                "s1_ts": prov.get_last_timestamp("STUDY_1", "records"),
                                "studya1_ts": prov.get_last_timestamp("STUDYA1", "records").isoformat(),
                                "study_pct_ts": prov.get_last_timestamp("STUDY%1", "records").isoformat(),
                            }}
                        ),
                        encoding="utf-8",
                    )

                verify_runtime_cas_and_delete()
            """
        ),
        encoding="utf-8",
    )

    dag_run = _load_dag_from_file(dag_file, "dag").test(
        logical_date=datetime(2026, 9, 21, tzinfo=timezone.utc)
    )
    assert str(dag_run.state) == "success"
    report = json.loads(rt_report.read_text(encoding="utf-8"))
    assert report["rt_ts"] == "2026-09-20T12:00:00+00:00"
    assert report["deleted_s1"] is True
    assert report["s1_ts"] is None
    assert report["studya1_ts"] == t_initial.isoformat()
    assert report["study_pct_ts"] == t_initial.isoformat()

    # 4. ORM transaction and batch_transaction failure rollback + SDTM lineage CAS
    with (
        pytest.raises(RuntimeError, match="orm_tx_boom"),
        provider.transaction("STUDY_ORM_ROLLBACK", "dm") as tx_fail,
    ):
        tx_fail["records_processed"] = 3
        raise RuntimeError("orm_tx_boom")
    assert provider.get_last_status("STUDY_ORM_ROLLBACK", "dm") == StreamExecutionStatus.FAILED

    with (
        pytest.raises(RuntimeError, match="orm_batch_boom"),
        provider.batch_transaction("STUDY_ORM_ROLLBACK", ["ae", "vs"]) as btx_fail,
    ):
        btx_fail["ae"]["records_processed"] = 2
        raise RuntimeError("orm_batch_boom")
    assert provider.get_last_status("STUDY_ORM_ROLLBACK", "ae") == StreamExecutionStatus.FAILED
    assert provider.get_last_status("STUDY_ORM_ROLLBACK", "vs") == StreamExecutionStatus.FAILED

    provider.record_sdtm_lineage(
        "STUDY_ORM_ROLLBACK",
        "dm",
        lineage_updates={"R1": {"domain": "DM", "seq": 1}},
        seq_watermarks={"S01": 1},
    )
    lin = provider.get_sdtm_lineage("STUDY_ORM_ROLLBACK", "dm")
    assert lin["sdtm_seq_watermarks"] == {"S01": 1}
