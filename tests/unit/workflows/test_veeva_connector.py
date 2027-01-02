"""Tests for the Veeva Vault connector, run against the in-memory simulated Vault."""

from __future__ import annotations

import asyncio
import csv
import json
import stat
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from filelock import FileLock

from imednet.errors import ConfigurationError
from imednet.spi.models import Site, Subject, Visit
from imednet_workflows.veeva import (
    SourceData,
    SyncAction,
    VeevaApiError,
    VeevaClient,
    VeevaConnector,
    VeevaCredentials,
    VeevaError,
    VeevaStudyConfig,
    async_fetch_source,
    build_dashboard,
    export_vault,
    load_config,
    open_connector,
    render_dashboard,
    save_config,
)
from imednet_workflows.veeva import client as client_module
from imednet_workflows.veeva.config import default_visit_mapping
from imednet_workflows.veeva.connector import adapt_mapping, read_history
from imednet_workflows.veeva.export import EXPORT_OBJECTS
from imednet_workflows.veeva.planner import record_key, scalar
from imednet_workflows.veeva.simulation import (
    SIMULATED_DNS,
    SIMULATED_STUDY_ID,
    SIMULATED_VAULT_ID,
    SimulatedVault,
    simulated_config,
)

STUDY = "STUDY-1"
CREDENTIALS = VeevaCredentials(
    username="user",
    password="hunter2-secret",  # pragma: allowlist secret
)  # pragma: allowlist secret


def subject(number: int, site: int = 1, status: str = "Enrolled", **extra: Any) -> Subject:
    return Subject(
        subject_id=number,
        site_id=site,
        site_name=f"Site {site}",
        subject_status=status,
        **{
            "subject_key": f"S-{number:03d}",
            "enrollment_start_date": "2026-01-05",
            "deleted": False,
            **extra,
        },
    )


def visit(number: int, subject_id: int, name: str = "Baseline", **extra: Any) -> Visit:
    return Visit(
        visit_id=number,
        subject_id=subject_id,
        subject_key=f"S-{subject_id:03d}",
        interval_name=name,
        **{"visit_date": "2026-01-10", "deleted": False, **extra},
    )


def make_source(subjects: list[Subject], visits: list[Visit] | None = None) -> SourceData:
    sites = [Site(site_id=1, site_name="Site 1"), Site(site_id=2, site_name="Site 2")]
    return SourceData(sites=sites, subjects=subjects, visits=visits or [])


@pytest.fixture
def vault() -> SimulatedVault:
    """Return a Vault with two Sites and one Visit Definition, but no Subjects."""
    vault = SimulatedVault()
    for number in (1, 2):
        vault.add(
            "site__v",
            id=f"SITE{number}",
            name__v=f"site  {number}",
            study__v=SIMULATED_STUDY_ID,
            study_country__v="0SC000000000001",
        )
    vault.add("visit_def__v", id="DEF1", name__v="Baseline", study__v=SIMULATED_STUDY_ID)
    return vault


@pytest.fixture
def connector(vault: SimulatedVault, tmp_path: Path) -> VeevaConnector:
    return VeevaConnector(
        vault.client(), simulated_config(STUDY), state_path=tmp_path / "state" / "map.json"
    )


def add_subject(vault: SimulatedVault, record_id: str, name: str, site: str, **extra: Any) -> None:
    vault.add(
        "subject__clin",
        id=record_id,
        name__v=name,
        site__v=site,
        study__v=SIMULATED_STUDY_ID,
        **extra,
    )


# --- sync ------------------------------------------------------------------------------------


def test_preview_writes_nothing(vault: SimulatedVault, connector: VeevaConnector) -> None:
    plan = connector.plan(make_source([subject(1)], [visit(10, 1)]))

    assert plan.counts["create"] == 2
    assert vault.writes == []


def test_apply_creates_linked_records_and_second_run_is_a_no_op(
    vault: SimulatedVault, connector: VeevaConnector
) -> None:
    source = make_source([subject(1), subject(2, site=2)], [visit(10, 1)])
    progress: list[tuple[int, int]] = []

    report = connector.apply(
        connector.plan(source), on_progress=lambda done, total: progress.append((done, total))
    )

    assert report.complete
    assert progress[-1] == (3, 3)
    subjects = {r["name__v"]: r for r in vault.records["subject__clin"].values()}
    assert subjects["S-001"]["edc_id__v"] == "imednet:STUDY-1:subject:1"
    assert subjects["S-001"]["subject_status__clin"] == ["enrolled__v"]
    assert subjects["S-001"]["enrolled_date__v"] == "2026-01-05"
    assert subjects["S-002"]["site__v"] == "SITE2"
    (created_visit,) = vault.records["visit__v"].values()
    assert created_visit["subject__v"] == subjects["S-001"]["id"]
    assert created_visit["visit_def__v"] == "DEF1"
    assert created_visit["study_country__v"] == "0SC000000000001"

    writes = len(vault.writes)
    again = connector.plan(source)
    assert again.counts["unchanged"] == 3
    assert connector.apply(again).unchanged == 3
    assert len(vault.writes) == writes


def test_existing_vault_records_are_linked_not_duplicated(
    vault: SimulatedVault, connector: VeevaConnector
) -> None:
    add_subject(vault, "SUBJ1", "s-001", "SITE1", subject_status__clin=["enrolled__v"])
    vault.add(
        "visit__v",
        id="VISIT1",
        name__v="Baseline",
        subject__v="SUBJ1",
        visit_def__v="DEF1",
        study__v=SIMULATED_STUDY_ID,
    )

    plan = connector.plan(make_source([subject(1)], [visit(10, 1)]))
    assert [c.action for c in plan.changes] == [SyncAction.LINK, SyncAction.LINK]
    assert connector.apply(plan).complete

    assert len(vault.records["subject__clin"]) == len(vault.records["visit__v"]) == 1
    assert vault.records["visit__v"]["VISIT1"]["visit_date__v"] == "2026-01-10"


def test_a_visit_on_another_date_is_not_adopted(
    vault: SimulatedVault, connector: VeevaConnector
) -> None:
    add_subject(vault, "SUBJ1", "S-001", "SITE1")
    vault.add(
        "visit__v",
        id="OTHER",
        subject__v="SUBJ1",
        visit_def__v="DEF1",
        visit_date__v="2025-12-01",
        study__v=SIMULATED_STUDY_ID,
    )

    plan = connector.plan(make_source([subject(1)], [visit(10, 1)]))

    assert plan.changes[1].action is SyncAction.CREATE


def test_update_sends_only_changed_fields_and_blank_never_clears(
    vault: SimulatedVault, connector: VeevaConnector
) -> None:
    connector.apply(connector.plan(make_source([subject(1)])))

    plan = connector.plan(make_source([subject(1, status="Withdrawn", enrollment_start_date=None)]))
    (change,) = plan.changes
    assert change.action is SyncAction.UPDATE
    assert change.values == {"subject_status__clin": "withdrawn__v"}
    assert change.changes[0].before == "enrolled__v"
    connector.apply(plan)

    (record,) = vault.records["subject__clin"].values()
    assert record["enrolled_date__v"] == "2026-01-05"


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        (subject(1, site=9), "no matching Vault Study Site"),
        (subject(1, status="Active"), "Status 'Active' has no mapping"),
        (subject(1, enrollment_start_date="soon"), "not a date"),
        (subject(1, subject_key="x" * 200), "longer than Vault's limit"),
        (subject(1, subject_key=None), "Vault requires Name"),
    ],
)
def test_unsafe_subjects_are_blocked_with_their_visits(
    vault: SimulatedVault, connector: VeevaConnector, row: Subject, reason: str
) -> None:
    plan = connector.plan(make_source([row], [visit(10, 1)]))

    assert [c.action for c in plan.changes] == [SyncAction.BLOCKED, SyncAction.BLOCKED]
    assert reason in (plan.changes[0].reason or "")
    assert "Subject is not in Vault" in (plan.changes[1].reason or "")
    report = connector.apply(plan)
    assert (report.blocked, report.complete, vault.writes) == (2, False, [])


def test_moved_deleted_and_ambiguous_rows_are_blocked(
    vault: SimulatedVault, connector: VeevaConnector
) -> None:
    source = make_source([subject(1), subject(2)], [visit(10, 1)])
    connector.apply(connector.plan(source))
    for record_id in ("A", "B"):
        add_subject(vault, record_id, "S-003", "SITE1")

    plan = connector.plan(
        make_source(
            [subject(1, site=2), subject(2, deleted=True), subject(3), subject(4, deleted=True)],
            [visit(10, 1, deleted=True), visit(11, 1, deleted=True), visit(12, 2)],
        )
    )

    reasons = [c.reason or "" for c in plan.changes]
    assert len(reasons) == 4
    assert "moved to another Site" in reasons[0]
    assert "Deleted in iMednet" in reasons[1]
    assert "2 unlinked Vault records" in reasons[2]
    assert "Deleted in iMednet" in reasons[3]


def test_visits_wait_while_their_subject_is_at_the_wrong_site(
    vault: SimulatedVault, connector: VeevaConnector
) -> None:
    connector.apply(connector.plan(make_source([subject(1)], [])))

    plan = connector.plan(make_source([subject(1, site=2)], [visit(10, 1)]))

    assert [c.action for c in plan.changes] == [SyncAction.BLOCKED, SyncAction.BLOCKED]
    assert "Subject moved to another Site" in (plan.changes[1].reason or "")


def test_explicit_maps_and_unmatched_definitions(
    vault: SimulatedVault, connector: VeevaConnector
) -> None:
    connector.config.site_map = {"1": "SITE2", "2": "MISSING"}
    connector.config.visit_definition_map = {"Day 1": "DEF1"}
    connector.config.status_map["Screened"] = ""

    plan = connector.plan(
        make_source(
            [subject(1, status="Screened"), subject(2, site=2)],
            [visit(10, 1, "Day 1"), visit(11, 1, "Unplanned")],
        )
    )

    first, second, day_one, unplanned = plan.changes
    assert first.values["site__v"] == "SITE2"
    assert "subject_status__clin" not in first.values
    assert second.action is SyncAction.BLOCKED
    assert day_one.values["visit_def__v"] == "DEF1"
    assert "visit_def__v" not in unplanned.values
    assert plan.warnings == ["No Vault Visit Definition matches: Unplanned."]
    assert plan.vault_subjects == {1: 0}

    connector.describe("visit__v").fields["visit_def__v"] = _required(connector, "visit_def__v")
    blocked = connector.plan(make_source([subject(1)], [visit(11, 1, "Unplanned")]))
    assert "no matching Vault Visit Definition" in (blocked.changes[1].reason or "")


def _required(connector: VeevaConnector, name: str) -> client_module.VaultField:
    current = connector.describe("visit__v").fields[name]
    return client_module.VaultField(name, current.label, current.type, True, False, True)


def test_repeated_rows_are_skipped_with_a_warning(connector: VeevaConnector) -> None:
    plan = connector.plan(make_source([subject(1), subject(1)], [visit(10, 1), visit(10, 1)]))

    assert plan.counts["create"] == 2
    assert len(plan.warnings) == 2


def test_failed_subject_skips_its_visit_but_not_other_rows(
    vault: SimulatedVault, connector: VeevaConnector, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = connector.plan(make_source([subject(1), subject(2)], [visit(10, 1), visit(11, 2)]))
    original = vault._write

    def reject_first(name: str, row: Any, key_field: str | None) -> dict[str, Any]:
        if row.get("name__v") == "S-001":
            return {
                "responseStatus": "FAILURE",
                "errors": [{"type": "INVALID_DATA", "message": "Rejected by a rule."}],
            }
        return original(name, row, key_field)

    monkeypatch.setattr(vault, "_write", reject_first)
    report = connector.apply(plan)

    assert len(report.applied) == 2
    assert [error for _, error in report.failed] == [
        "INVALID_DATA: Rejected by a rule.",
        "Skipped because its Subject was not created.",
    ]


def test_lost_connection_stops_and_reports_every_row(
    connector: VeevaConnector, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("imednet_workflows.veeva.connector.MAX_BATCH_SIZE", 1)
    plan = connector.plan(make_source([subject(1), subject(2)]))

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise VeevaError("Could not reach Vault.")

    monkeypatch.setattr(connector.client, "upsert", fail)
    report = connector.apply(plan)

    assert "Outcome unknown" in report.failed[0][1]
    assert "Not attempted" in report.failed[1][1]


def test_rejected_batch_fails_its_rows_only(
    connector: VeevaConnector, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = connector.plan(make_source([subject(1)]))

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise VeevaApiError("INSUFFICIENT_ACCESS", "No create permission.")

    monkeypatch.setattr(connector.client, "upsert", fail)

    assert "INSUFFICIENT_ACCESS" in connector.apply(plan).failed[0][1]


def test_history_has_no_field_values_and_files_are_private(
    connector: VeevaConnector, tmp_path: Path
) -> None:
    connector.apply(connector.plan(make_source([subject(1)])))

    path = tmp_path / "state" / "map.json"
    (run,) = read_history(path)
    assert (run["applied"], run["records"][0]["ok"]) == (1, True)
    history = path.with_suffix(".history.jsonl")
    assert "S-001" not in history.read_text()
    if sys.platform != "win32":
        assert stat.S_IMODE(history.stat().st_mode) == 0o600
    history.write_text("not json\n")
    with pytest.raises(ConfigurationError, match="damaged"):
        read_history(path)


def test_apply_guards_study_and_concurrent_runs(connector: VeevaConnector, tmp_path: Path) -> None:
    plan = connector.plan(make_source([subject(1)]))
    with (
        FileLock(tmp_path / "state" / "map.lock"),
        pytest.raises(ConfigurationError, match="already running"),
    ):
        connector.apply(plan)
    plan.study_key = "OTHER"
    with pytest.raises(ConfigurationError, match="different Study"):
        connector.apply(plan)


def test_history_failure_does_not_hide_a_successful_write(
    connector: VeevaConnector, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*_args: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(connector, "_record_history", full)
    report = connector.apply(connector.plan(make_source([subject(1)])))

    assert report.complete
    assert report.history_error == "OSError"


# --- check and mapping -----------------------------------------------------------------------


def test_check_reports_every_mapping_problem(
    vault: SimulatedVault, connector: VeevaConnector
) -> None:
    assert connector.check() == []
    config = connector.config
    config.vault_study_id = "UNKNOWN"
    config.subjects.fields = {"nope__v": "subject_key", "name__v": "subject_status"}
    config.subjects.fields["subject_status__clin"] = "enrollment_start_date"
    config.subjects.constants = {"missing__c": "x"}
    config.subjects.key_field = "name__v"
    assert config.visits is not None
    config.visits.fields = {"visit_date__v": "interval_name"}
    fields = {f["name"]: f for f in vault.schema["visit__v"]["fields"]}
    fields["planned_date__v"]["required"] = True
    vault.schema["visit__v"]["relationships"] = []

    messages = " | ".join(
        f"{i.level}: {i.message}" for i in VeevaConnector(vault.client(), config).check()
    )

    for expected in (
        "Study UNKNOWN was not found",
        "subject__clin.name__v must exist, be unique",
        "nope__v does not exist",
        "is a String field and cannot hold 'subject_status'",
        "is a Picklist field and cannot hold 'enrollment_start_date'",
        "missing__c (constant) does not exist",
        "is a Date field and cannot hold 'interval_name'",
        "visit__v has no clear reference to study__v",
        "warning: visit__v.planned_date__v",
    ):
        assert expected in messages
    with pytest.raises(ConfigurationError, match="needs attention"):
        VeevaConnector(vault.client(), config).plan(make_source([]))


def test_check_validates_status_values(vault: SimulatedVault, connector: VeevaConnector) -> None:
    connector.config.status_map = {"Enrolled": "typo__v"}
    assert "'typo__v'" in connector.check()[0].message

    status = next(
        f for f in vault.schema["subject__clin"]["fields"] if f["name"] == "subject_status__clin"
    )
    del status["picklist"]
    fresh = VeevaConnector(vault.client(), connector.config)
    assert fresh.check()[0].level == "warning"
    assert fresh.suggest_status_map() == ({}, {})


def test_status_suggestions_use_the_vaults_own_labels(connector: VeevaConnector) -> None:
    suggested, values = connector.suggest_status_map()

    assert suggested["Screened"] == "in_screening__v"
    assert suggested["Completed"] == "complete__v"
    assert values["enrolled__v"] == "Enrolled"


def test_adapt_mapping_drops_fields_this_vault_lacks(connector: VeevaConnector) -> None:
    mapping = connector.config.subjects
    mapping.fields["other__c"] = "subject_key"

    assert adapt_mapping(mapping, connector.describe("subject__clin")) == ["other__c"]


def test_subjects_only_sync(connector: VeevaConnector) -> None:
    connector.config.visits = None

    plan = connector.plan(make_source([subject(1)], [visit(10, 1)]))

    assert [c.kind for c in plan.changes] == ["subject"]
    assert connector.apply(plan).complete


def test_config_round_trip_and_validation(tmp_path: Path) -> None:
    path = tmp_path / "map.json"
    save_config(simulated_config(STUDY), path)
    assert load_config(path) == simulated_config(STUDY)
    assert "password" not in path.read_text()

    with pytest.raises(ConfigurationError, match="imednet veeva setup"):
        load_config(tmp_path / "missing.json")
    data = json.loads(path.read_text())
    data["subjects"]["fields"] = {"name__v": "password"}
    data["vault_study_id"] = "x' OR '1"
    data["extra"] = 1
    path.write_text(json.dumps(data))
    with pytest.raises(
        ConfigurationError, match=r"vault_study_id.*unknown iMednet attribute|extra"
    ):
        load_config(path)


def test_open_connector_uses_the_saved_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("IMEDNET_SIMULATION_MODE", raising=False)
    for name in ("USERNAME", "PASSWORD", "ACCESS_TOKEN"):
        monkeypatch.delenv(f"IMEDNET_VEEVA_{name}", raising=False)
    path = tmp_path / "map.json"
    save_config(simulated_config(STUDY), path)

    with pytest.raises(ConfigurationError, match="IMEDNET_VEEVA_ACCESS_TOKEN"):
        open_connector(STUDY, make_source([]), config_path=path)
    with pytest.raises(ConfigurationError, match="is for Study"):
        open_connector("OTHER", make_source([]), config_path=path)
    monkeypatch.setenv("IMEDNET_VEEVA_USERNAME", "user")
    monkeypatch.setenv("IMEDNET_VEEVA_PASSWORD", "pw")
    connector = open_connector(STUDY, make_source([]), config_path=path)
    assert not connector.simulated
    connector.client.close()


# --- client ----------------------------------------------------------------------------------


class Script:
    """Replays canned responses and records the requests."""

    def __init__(self, *responses: Any) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        if isinstance(response, httpx.Response):
            return response
        return httpx.Response(200, json=response)


LOGIN = {
    "responseStatus": "SUCCESS",
    "sessionId": "SESSION",
    "vaultId": SIMULATED_VAULT_ID,
    "vaultIds": [{"id": SIMULATED_VAULT_ID, "url": f"https://{SIMULATED_DNS}/api"}],
}
EMPTY = {"responseStatus": "SUCCESS", "data": []}


def failure(kind: str) -> dict[str, Any]:
    return {"responseStatus": "FAILURE", "errors": [{"type": kind, "message": "Details."}]}


def make_client(script: Script, credentials: VeevaCredentials = CREDENTIALS) -> VeevaClient:
    return VeevaClient(
        SIMULATED_DNS, SIMULATED_VAULT_ID, credentials, transport=httpx.MockTransport(script)
    )


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(client_module.time, "sleep", recorded.append)
    return recorded


def test_login_then_logout() -> None:
    script = Script(LOGIN, EMPTY, EMPTY)
    with make_client(script) as client:
        assert list(client.query("SELECT id FROM site__v")) == []

    login, query, logout = script.requests
    assert "Authorization" not in login.headers
    assert b"vaultDNS=simulated-ctms.veevavault.com" in login.content
    assert query.headers["Authorization"] == "SESSION"
    assert (logout.method, logout.url.path) == ("DELETE", "/api/v26.3/session")


def test_access_token_verifies_vault_identity_and_sends_bearer_without_logout() -> None:
    script = Script(LOGIN, EMPTY)
    with make_client(script, VeevaCredentials(access_token="veeva-vault-token")) as client:
        list(client.query("SELECT id FROM site__v"))

    verify, query = script.requests
    assert (verify.method, verify.url.path) == ("GET", "/api/v26.3/auth")
    assert verify.headers["Authorization"] == "Bearer veeva-vault-token"
    assert (query.method, query.url.path) == ("POST", "/api/v26.3/query")
    assert query.headers["Authorization"] == "Bearer veeva-vault-token"


@pytest.mark.parametrize(
    "auth_payload",
    [
        {**LOGIN, "vaultId": 7},
        {**LOGIN, "vaultIds": [{"id": SIMULATED_VAULT_ID, "url": "https://other.veevavault.com"}]},
        {"responseStatus": "SUCCESS", "data": []},
    ],
)
def test_access_token_mismatching_vault_raises_before_any_query_or_write(
    auth_payload: dict[str, Any],
) -> None:
    script = Script(auth_payload, EMPTY)
    with (
        make_client(script, VeevaCredentials(access_token="veeva-vault-token")) as client,
        pytest.raises(ConfigurationError, match="Nothing was read or written"),
    ):
        list(client.query("SELECT id FROM site__v"))

    assert [(r.method, r.url.path) for r in script.requests] == [("GET", "/api/v26.3/auth")]


@pytest.mark.parametrize(
    "login",
    [
        {**LOGIN, "vaultId": 7},
        {**LOGIN, "vaultIds": [{"id": SIMULATED_VAULT_ID, "url": "https://other.veevavault.com"}]},
    ],
)
def test_landing_in_another_vault_stops_before_any_other_request(login: dict[str, Any]) -> None:
    script = Script(login, EMPTY)
    with (
        make_client(script) as client,
        pytest.raises(ConfigurationError, match="Nothing was read or written"),
    ):
        list(client.query("SELECT id FROM site__v"))

    assert [r.method for r in script.requests] == ["POST", "DELETE"]


def test_query_follows_pages_on_the_same_host_only() -> None:
    page = {"responseStatus": "SUCCESS", "data": [{"id": "1"}]}
    more = {**page, "responseDetails": {"next_page": "/api/v26.3/query/abc?pageoffset=1"}}
    evil = {**page, "responseDetails": {"next_page": "https://evil.example/api/x"}}
    script = Script(LOGIN, more, page, evil, EMPTY)
    with make_client(script) as client:
        assert len(list(client.query("SELECT id FROM site__v"))) == 2
        assert script.requests[2].method == "POST"
        with pytest.raises(VeevaError, match="different host"):
            list(client.query("SELECT id FROM site__v"))


def test_transient_failures_are_retried(sleeps: list[float]) -> None:
    script = Script(
        LOGIN,
        httpx.ConnectError("down"),
        httpx.Response(503),
        failure("API_LIMIT_EXCEEDED"),
        EMPTY,
        EMPTY,
    )
    with make_client(script) as client:
        assert list(client.query("SELECT id FROM site__v")) == []

    assert sleeps == [2.0, 4.0, 30.0]


def test_retries_are_bounded(sleeps: list[float]) -> None:
    script = Script(LOGIN, *[httpx.ConnectError("down")] * 4, httpx.ConnectError("down"))
    with make_client(script) as client, pytest.raises(VeevaError, match="Could not reach"):
        list(client.query("SELECT id FROM site__v"))

    assert len(sleeps) == 3


def test_expired_session_logs_in_once_more() -> None:
    expired = failure("INVALID_SESSION_ID")
    script = Script(LOGIN, expired, LOGIN, EMPTY, expired, LOGIN, expired, EMPTY)
    with make_client(script) as client:
        list(client.query("SELECT id FROM site__v"))
        with pytest.raises(VeevaApiError, match="INVALID_SESSION_ID"):
            list(client.query("SELECT id FROM site__v"))


def test_login_failure_is_not_retried_and_hides_the_password(sleeps: list[float]) -> None:
    script = Script(failure("USERNAME_OR_PASSWORD_INCORRECT"))
    with make_client(script) as client, pytest.raises(VeevaApiError) as caught:
        client.login()

    assert len(script.requests) == 1
    assert sleeps == []
    assert "hunter2-secret" not in f"{caught.value}{caught.value!r}{CREDENTIALS!r}"


@pytest.mark.parametrize(
    "response",
    [httpx.Response(200, text="<html>"), httpx.Response(200, json=[]), {"unexpected": 1}],
)
def test_unexpected_responses_are_reported(response: Any) -> None:
    script = Script(LOGIN, response, EMPTY)
    with make_client(script) as client, pytest.raises(VeevaError, match="unexpected response"):
        list(client.query("SELECT id FROM site__v"))


def test_login_without_a_session_is_an_error() -> None:
    script = Script({"responseStatus": "SUCCESS"}, EMPTY)
    with make_client(script) as client, pytest.raises(VeevaError, match="no session"):
        client.login()


def test_bulk_write_limits_and_row_count_mismatch() -> None:
    script = Script(LOGIN, EMPTY, EMPTY)
    with make_client(script) as client:
        with pytest.raises(ValueError, match="at most 500"):
            client.update("subject__clin", [{}] * 501)
        with pytest.raises(VeevaError, match="does not match"):
            client.upsert("subject__clin", "edc_id__v", [{"name__v": "x"}])
    assert script.requests[1].url.params["idParam"] == "edc_id__v"


@pytest.mark.parametrize(
    "host", ["", "localhost", "a.com/x", "http://a.com", "user@a.com", "a.com:1"]
)
def test_bad_hosts_are_rejected(host: str) -> None:
    with pytest.raises(ConfigurationError):
        VeevaClient(host, 1, CREDENTIALS)


def test_bad_identifiers_are_rejected() -> None:
    with pytest.raises(ConfigurationError, match="API version"):
        VeevaClient(SIMULATED_DNS, 1, CREDENTIALS, api_version="latest")
    with pytest.raises(ConfigurationError, match="object or field"):
        client_module.vql_name("a b")
    with pytest.raises(ConfigurationError, match="record ID"):
        client_module.vql_id("a'b")


def test_reference_field_prefers_the_standard_name() -> None:
    meta = client_module.VaultObject(
        "x", {}, {"subject__clin": ("other__c", "subject__v"), "a__v": ("b__c", "c__c")}
    )
    assert meta.reference_field("subject__clin") == "subject__v"
    assert meta.reference_field("a__v") is None


def test_small_helpers() -> None:
    assert record_key("A", "visit", 3) == "imednet:A:visit:3"
    assert [scalar(v) for v in ([], ["a"], ["a", "b"], True, "", 3)] == [
        None,
        "a",
        "a,b",
        "true",
        None,
        "3",
    ]


def test_simulated_vault_rejects_what_it_does_not_know(vault: SimulatedVault) -> None:
    with vault.client() as client:
        with pytest.raises(VeevaApiError, match="does not exist"):
            client.describe("unknown__c")
        with pytest.raises(VeevaApiError, match="Unsupported query"):
            list(client.query("SELECT id FROM site__v ORDER BY id"))
        assert not client.update("site__v", [{"id": "GONE"}])[0].ok
        row = {"edc_id__v": "k", "name__v": "a"}
        first = client.upsert("subject__clin", "edc_id__v", [row])[0]
        assert client.upsert("subject__clin", "edc_id__v", [row])[0] == first


# --- dashboard and export --------------------------------------------------------------------


def test_dashboard_counts_and_hides_subject_identifiers(connector: VeevaConnector) -> None:
    source = make_source(
        [
            subject(1),
            subject(2, enrollment_start_date=None),
            subject(3, status="<b>Odd</b>"),
            subject(4, deleted=True),
            subject(5, status="Withdrawn", enrollment_start_date="2026-03-01"),
        ],
        [visit(10, 1), visit(11, 1, deleted=True), visit(12, 4)],
    )
    connector.apply(connector.plan(make_source([subject(1)])))

    data = build_dashboard(source, connector.plan(source), simulated=True)

    assert data.subjects == 4
    assert data.alignment["Subjects"].in_sync == 1
    assert data.alignment["Subjects"].attention == 1
    assert data.enrollment == [("2026-01-05", 2), ("2026-03-01", 3)]
    assert data.enrolled_without_date == 1
    assert (data.sites[0].vault_subjects, data.sites[0].visits, data.sites[0].attention) == (
        1,
        1,
        1,
    )

    html = render_dashboard(data)
    assert "S-00" not in html
    assert "<b>Odd" not in html
    assert "Simulated data" in html
    assert "http" not in html.replace("http-equiv", "")
    json.dumps(data.to_dict())


def test_dashboard_with_no_data(connector: VeevaConnector) -> None:
    source = make_source([subject(1, enrollment_start_date="unknown", status="")])
    empty = SourceData([], [], [])

    html = render_dashboard(build_dashboard(empty, connector.plan(empty)))
    for message in (
        "No Subjects yet",
        "Nothing to sync",
        "No enrollment dates",
        "Nothing is blocked",
    ):
        assert message in html
    assert "Simulated data" not in html
    assert build_dashboard(source, connector.plan(source)).subjects_by_status == {"No status": 1}


def test_dashboard_axis_steps_stay_round() -> None:
    from imednet_workflows.veeva.dashboard import _axis_step

    assert [_axis_step(n) for n in (1, 5, 6, 24, 60, 1200)] == [1, 1, 2, 5, 20, 500]


@pytest.mark.parametrize("mask", [True, False])
def test_export_masks_subject_text_and_lists_skipped_objects(
    vault: SimulatedVault, connector: VeevaConnector, tmp_path: Path, mask: bool
) -> None:
    add_subject(vault, "SUBJ1", "=S-001", "SITE1", subject_status__clin=["enrolled__v"])
    vault.schema["milestone__v"] = {"fields": [], "relationships": []}

    result = export_vault(connector.client, connector.config, tmp_path / "out", mask_phi=mask)

    with (tmp_path / "out" / "subject__clin.csv").open(newline="") as handle:
        (row,) = csv.DictReader(handle)
    assert row["name__v"] == ("***MASKED***" if mask else "'=S-001")
    assert (row["id"], row["subject_status__clin"]) == ("SUBJ1", "enrolled__v")
    with (tmp_path / "out" / "site__v.csv").open(newline="") as handle:
        assert [r["name__v"] for r in csv.DictReader(handle)] == ["site  1", "site  2"]
    assert result.rows["site__v"] == 2
    assert "no reference to a Study" in result.skipped["milestone__v"]
    assert "does not exist" in result.skipped["quality_issue__v"]
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert manifest["masked"] is mask
    assert vault.writes == []


@pytest.mark.parametrize("visit_object", ["event__v", "custom_visit__c"])
@pytest.mark.parametrize("mask", [True, False])
def test_export_includes_configured_visit_object_and_applies_phi_masking(
    vault: SimulatedVault, tmp_path: Path, visit_object: str, mask: bool
) -> None:
    add_subject(vault, "SUBJ1", "S-001", "SITE1", subject_status__clin=["enrolled__v"])
    vault.schema[visit_object] = dict(vault.schema["visit__v"])
    vault.records[visit_object] = {}
    vault.add(
        visit_object,
        id="VIS1",
        name__v="=Baseline",
        subject__v="SUBJ1",
        visit_def__v="DEF1",
        visit_date__v="2026-01-10",
        study__v=SIMULATED_STUDY_ID,
    )
    config = simulated_config(STUDY).model_copy(
        update={"visits": default_visit_mapping().model_copy(update={"object_name": visit_object})}
    )

    with vault.client() as client:
        result = export_vault(client, config, tmp_path / "out", mask_phi=mask)

    with (tmp_path / "out" / f"{visit_object}.csv").open(newline="") as handle:
        (row,) = csv.DictReader(handle)
    assert row["name__v"] == ("***MASKED***" if mask else "'=Baseline")
    assert (row["id"], row["subject__v"], row["visit_date__v"]) == ("VIS1", "SUBJ1", "2026-01-10")
    assert result.rows[visit_object] == 1
    assert visit_object not in result.skipped
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert manifest["masked"] is mask
    assert manifest["rows"][visit_object] == 1
    assert visit_object not in manifest["skipped"]
    assert vault.writes == []


def test_export_handles_disabled_visits(vault: SimulatedVault, tmp_path: Path) -> None:
    config = simulated_config(STUDY).model_copy(update={"visits": None})
    visited: list[str] = []

    with vault.client() as client:
        result = export_vault(client, config, tmp_path / "out", on_object=visited.append)

    assert visited == list(dict.fromkeys((*EXPORT_OBJECTS, config.subjects.object_name)))
    assert result.rows["site__v"] == 2
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert manifest["rows"]["site__v"] == 2
    assert vault.writes == []


def test_export_deduplicates_default_visit_object(
    vault: SimulatedVault, connector: VeevaConnector, tmp_path: Path
) -> None:
    visited: list[str] = []

    export_vault(connector.client, connector.config, tmp_path / "out", on_object=visited.append)

    assert visited.count("visit__v") == 1
    assert visited == list(EXPORT_OBJECTS)
    describe_calls = [
        path for method, path in vault.requests if method == "GET" and path.endswith("/visit__v")
    ]
    assert len(describe_calls) == 1


@pytest.mark.parametrize(
    ("visit_object", "unlinked", "expected_reason"),
    [
        ("missing_visit__c", False, "does not exist"),
        ("unlinked_visit__c", True, "no reference to a Study"),
    ],
)
def test_export_skips_missing_or_unlinked_configured_visit_object(
    vault: SimulatedVault,
    tmp_path: Path,
    visit_object: str,
    unlinked: bool,
    expected_reason: str,
) -> None:
    if unlinked:
        vault.schema[visit_object] = {"fields": [], "relationships": []}
    config = simulated_config(STUDY).model_copy(
        update={"visits": default_visit_mapping().model_copy(update={"object_name": visit_object})}
    )

    with vault.client() as client:
        result = export_vault(client, config, tmp_path / "out")

    assert visit_object not in result.rows
    assert expected_reason in result.skipped[visit_object]
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert visit_object not in manifest["rows"]
    assert expected_reason in manifest["skipped"][visit_object]
    assert vault.writes == []


def test_config_rejects_unknown_study_config_values() -> None:
    with pytest.raises(ValueError, match="Invalid Vault DNS"):
        VeevaStudyConfig(study_key="A", vault_dns="nope", vault_id=1, vault_study_id="X")


async def test_async_fetch_source_runs_requests_concurrently() -> None:
    started = 0
    all_started = asyncio.Event()

    async def wait_for_all() -> None:
        nonlocal started
        started += 1
        if started == 3:
            all_started.set()
        await asyncio.wait_for(all_started.wait(), timeout=1.0)

    class ConcurrentAsyncSDK:
        async def get_sites(self, study_key: str) -> list[Site]:
            assert study_key == STUDY
            await wait_for_all()
            return [Site(site_id=1, site_name="Site 1")]

        async def get_subjects(self, study_key: str) -> list[Subject]:
            assert study_key == STUDY
            await wait_for_all()
            return [subject(1)]

        async def get_visits(self, study_key: str) -> list[Visit]:
            assert study_key == STUDY
            await wait_for_all()
            return [visit(10, 1)]

    source = await async_fetch_source(ConcurrentAsyncSDK(), STUDY)  # type: ignore[arg-type]

    assert started == 3
    assert [s.site_id for s in source.sites] == [1]
    assert [s.subject_id for s in source.subjects] == [1]
    assert [v.visit_id for v in source.visits] == [10]


def test_check_filters_study_query_by_id(
    vault: SimulatedVault, connector: VeevaConnector, monkeypatch: pytest.MonkeyPatch
) -> None:
    queries: list[str] = []
    original_query = vault._query

    def record_query(vql: str) -> dict[str, Any]:
        queries.append(vql)
        return original_query(vql)

    monkeypatch.setattr(vault, "_query", record_query)

    assert connector.check() == []
    assert queries == [f"SELECT id FROM study__v WHERE id = '{SIMULATED_STUDY_ID}'"]

    queries.clear()
    connector.config.vault_study_id = "MISSING123"
    issues = connector.check()
    assert queries == ["SELECT id FROM study__v WHERE id = 'MISSING123'"]
    assert any(
        issue.level == "error" and "Vault Study MISSING123 was not found" in issue.message
        for issue in issues
    )
