"""Tests for ``imednet veeva``, offline against the simulated Vault."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from imednet import ImednetSDK, cli
from imednet_workflows.veeva import (
    VeevaApiError,
    fetch_source,
    load_config,
    resolve_config_path,
    save_config,
)
from imednet_workflows.veeva import cli as veeva_cli
from imednet_workflows.veeva import session as veeva_session
from imednet_workflows.veeva.simulation import (
    SIMULATED_DNS,
    SIMULATED_VAULT_ID,
    SimulatedVault,
    simulated_config,
)

STUDY = "DEMO-STUDY"
Run = Callable[..., tuple[int, str, str]]


@pytest.fixture
def run(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Run:
    """Run ``imednet veeva ... --simulation`` and return the exit code, stdout and stderr."""
    for name in ("USERNAME", "PASSWORD", "ACCESS_TOKEN"):
        monkeypatch.delenv(f"IMEDNET_VEEVA_{name}", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)

    def _run(command: str, *args: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = 0
        try:
            cli.app(["veeva", command, STUDY, *args, "--simulation"])
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else int(exc.code is not None)
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    return _run


@pytest.fixture
def real_vault(run: Run, monkeypatch: pytest.MonkeyPatch) -> SimulatedVault:
    """Make the CLI take its real-Vault path, but answer from an in-memory Vault."""
    with ImednetSDK(simulation_mode=True) as sdk:
        vault = SimulatedVault.for_source(fetch_source(sdk, STUDY))
    for module in (veeva_cli, veeva_session):
        monkeypatch.setattr(module, "is_simulation_mode_active", lambda _sdk: False)
        monkeypatch.setattr(module, "VeevaClient", lambda *_args, **_kwargs: vault.client())
    monkeypatch.setenv("IMEDNET_VEEVA_ACCESS_TOKEN", "token")
    return vault


@pytest.fixture
def mapping(tmp_path: Path) -> str:
    path = tmp_path / "map.json"
    save_config(simulated_config(STUDY), path)
    return str(path)


def answer(monkeypatch: pytest.MonkeyPatch, *answers: str) -> list[str]:
    """Pretend a person is at the terminal, giving *answers* in order. Return the questions."""
    remaining, questions = list(answers), []

    def reply(question: str, **kwargs: Any) -> str:
        questions.append(question)
        return remaining.pop(0) or str(kwargs.get("default") or "")

    monkeypatch.setattr(veeva_cli, "_can_prompt", lambda _options: True)
    monkeypatch.setattr(veeva_cli, "prompt_input", reply)
    monkeypatch.setattr(veeva_cli, "prompt_confirm", lambda _question: reply(_question) == "y")
    return questions


# --- simulation ------------------------------------------------------------------------------


def test_preview_and_apply_in_simulation(run: Run) -> None:
    code, out, err = run("sync")
    assert code == 0
    assert "Link existing" in out
    assert "Preview only. Add --apply" in out
    assert "in-memory Vault" in err

    code, out, _ = run("sync", "--apply", "--yes")
    assert code == 0
    assert "Written: 3, failed: 0" in out


def test_sync_json_is_one_clean_document(run: Run) -> None:
    code, out, _ = run("sync", "--apply", "--yes", "--format", "json")

    payload = json.loads(out)
    assert (code, payload["resource"], payload["status"]) == (0, "veeva_sync", "complete")
    assert all(item["applied"] for item in payload["items"])
    preview = json.loads(run("sync", "--format", "json")[1])
    assert not any(item["applied"] for item in preview["items"])
    assert preview["items"][0]["changes"][0]["before"] == "in_screening__v"


def test_apply_without_yes_never_writes_unattended(run: Run) -> None:
    code, _, err = run("sync", "--apply")

    assert code == 1
    assert "Pass --yes" in err


def test_other_simulated_commands(run: Run, tmp_path: Path) -> None:
    assert "Ready to sync." in run("check")[1]
    assert json.loads(run("check", "--format", "json")[1])["count"] == 0
    assert "needs no setup" in run("setup")[1]
    assert "has not been synced" in run("status")[1]

    code, out, _ = run("dashboard")
    page = tmp_path / f"{STUDY}-vault-dashboard.html"
    assert code == 0
    assert str(page) in out
    assert "Simulated data" in page.read_text(encoding="utf-8")

    code, out, _ = run("export", "--output-dir", "out")
    assert code == 0
    assert "Skipped" in out
    assert (tmp_path / "out" / "manifest.json").exists()
    assert json.loads(run("export", "--output-dir", "out", "--format", "json")[1])["count"] == 14


def test_dashboard_json_and_open(run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert json.loads(run("dashboard", "--format", "json")[1])["items"][0]["study_key"] == STUDY
    assert list(tmp_path.glob("*.html")) == []

    opened: list[str] = []
    monkeypatch.setattr(veeva_cli.webbrowser, "open", opened.append)
    out = run("dashboard", "--output", "d.html", "--open", "--format", "json")[1]
    assert json.loads(out)["resource"] == "veeva_dashboard"
    assert opened == [(tmp_path / "d.html").resolve().as_uri()]


# --- real Vault path -------------------------------------------------------------------------


def test_sync_confirms_then_records_history(
    run: Run, real_vault: SimulatedVault, mapping: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    questions = answer(monkeypatch, "n", "y")

    assert "Nothing was written." in run("sync", "--apply", "--config", mapping)[1]
    assert real_vault.writes == []
    assert run("sync", "--apply", "--config", mapping)[0] == 0
    assert questions[0] == f"Write 3 rows to {SIMULATED_DNS}?"

    code, out, _ = run("sync", "--apply", "--all", "--config", mapping)
    assert code == 0
    assert "In sync: 3" in out
    assert json.loads(run("status", "--config", mapping, "--format", "json")[1])["count"] == 1
    assert "finished" in run("status", "--config", mapping)[1].lower()


def test_blocked_rows_exit_with_1_only_when_applying(
    run: Run, real_vault: SimulatedVault, mapping: str
) -> None:
    config = load_config(Path(mapping))
    config.status_map = {}
    save_config(config, Path(mapping))

    code, out, _ = run("sync", "--config", mapping)
    assert code == 0
    assert "has no mapping" in out
    assert run("sync", "--apply", "--yes", "--config", mapping)[0] == 1


def test_failed_rows_are_listed_and_exit_with_1(
    run: Run, real_vault: SimulatedVault, mapping: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(name: str, *_args: Any) -> dict[str, Any]:
        return {"responseStatus": "FAILURE", "errors": [{"type": "X", "message": "No."}]}

    monkeypatch.setattr(real_vault, "_write", refuse)

    code, out, _ = run("sync", "--apply", "--yes", "--config", mapping)
    assert code == 1
    assert "Failed: SUBJ-001 / Baseline: X: No." in out
    code, out, _ = run("sync", "--apply", "--yes", "--format", "json", "--config", mapping)
    assert (code, json.loads(out)["status"]) == (1, "partial")


def test_check_fails_when_the_mapping_is_wrong(
    run: Run, real_vault: SimulatedVault, mapping: str
) -> None:
    config = load_config(Path(mapping))
    config.subjects.fields["gone__c"] = "subject_key"
    save_config(config, Path(mapping))

    code, out, _ = run("check", "--config", mapping)
    assert code == 1
    assert "gone__c" in out


def test_missing_mapping_and_credentials_explain_the_fix(
    run: Run, real_vault: SimulatedVault, mapping: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, _, err = run("sync")
    assert code == 1
    assert "imednet veeva setup" in err

    monkeypatch.delenv("IMEDNET_VEEVA_ACCESS_TOKEN")
    code, _, err = run("sync", "--config", mapping)
    assert code == 1
    assert "IMEDNET_VEEVA_USERNAME" in err


def test_credentials_are_asked_for_with_a_hidden_password(
    run: Run, real_vault: SimulatedVault, mapping: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("IMEDNET_VEEVA_ACCESS_TOKEN")
    questions = answer(monkeypatch, "me")
    hidden: list[str] = []
    monkeypatch.setattr(veeva_cli.getpass, "getpass", lambda prompt: hidden.append(prompt) or "pw")

    assert run("check", "--config", mapping)[0] == 0
    assert questions == ["Vault user name"]
    assert len(hidden) == 1


# --- setup -----------------------------------------------------------------------------------

FLAGS = ("--vault-dns", SIMULATED_DNS, "--vault-id", str(SIMULATED_VAULT_ID))


def test_setup_with_flags_saves_a_working_mapping(run: Run, real_vault: SimulatedVault) -> None:
    code, out, _ = run("setup", *FLAGS, "--vault-study", "simulated study")

    assert code == 0, out
    assert f"imednet veeva sync {STUDY}" in out
    with ImednetSDK(simulation_mode=True) as sdk:
        config = load_config(resolve_config_path(STUDY, sdk=sdk))
    assert config.status_map["Enrolled"] == "enrolled__v"
    assert run("sync")[0] == 0

    code, _, err = run("setup", *FLAGS, "--vault-study", "simulated study")
    assert code == 1
    assert "--replace" in err


def test_setup_asks_for_what_is_missing(
    run: Run, real_vault: SimulatedVault, mapping: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fields = real_vault.schema["subject__clin"]["fields"]
    fields[:] = [f for f in fields if f["name"] != "enrolled_date__v"]
    status = next(f for f in fields if f["name"] == "subject_status__clin")
    status["name"] = "subject_status__v"
    monkeypatch.setattr(veeva_cli.VeevaConnector, "suggest_status_map", _no_suggestions)
    questions = answer(
        monkeypatch, "y", SIMULATED_DNS, str(SIMULATED_VAULT_ID), "Nope", "Simulated Study",
        "Wrong", "enrolled", "",
    )  # fmt: skip

    code, out, err = run("setup", "--config", mapping, "--no-visits")

    assert code == 0, out + err
    config = load_config(Path(mapping))
    assert config.visits is None
    assert config.status_map == {"Enrolled": "enrolled__v"}
    assert config.subjects.fields == {
        "name__v": "subject_key",
        "subject_status__v": "subject_status",
    }
    assert "enrolled_date__v" in err
    assert "No single Vault Study matches 'Nope'" in err
    assert "'Wrong' is not one of" in err
    assert questions[0].startswith("Replace the mapping")


def _no_suggestions(_self: Any) -> tuple[dict[str, str], dict[str, str]]:
    return {}, {"enrolled__v": "Enrolled", "withdrawn__v": "Withdrawn"}


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        ((), "Pass --vault-dns"),
        (("--vault-dns", SIMULATED_DNS, "--vault-id", "abc"), "must be a number"),
        ((*FLAGS, "--vault-study", "Other"), "No single Vault Study matches"),
    ],
)
def test_setup_problems_are_explained(
    run: Run, real_vault: SimulatedVault, flags: tuple[str, ...], message: str
) -> None:
    code, _, err = run("setup", *flags)

    assert code == 1
    assert message in err


def test_setup_with_no_visible_study_or_unmapped_status(
    run: Run, real_vault: SimulatedVault, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(veeva_cli.VeevaConnector, "suggest_status_map", _no_suggestions)
    code, _, err = run("setup", *FLAGS, "--vault-study", "Simulated Study")
    assert code == 0
    assert "'Enrolled' is not mapped" in err

    real_vault.records["study__v"].clear()
    code, _, err = run("setup", *FLAGS, "--replace")
    assert code == 1
    assert "cannot see any Study" in err


def test_vault_errors_do_not_leak_the_token(
    run: Run, real_vault: SimulatedVault, mapping: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IMEDNET_VEEVA_ACCESS_TOKEN", "veeva-vault-abc123")

    def fail(_self: Any) -> Any:
        raise VeevaApiError("X", "Bad token veeva-vault-abc123")

    monkeypatch.setattr(veeva_cli.VeevaConnector, "check", fail)
    code, out, err = run("check", "--config", mapping)

    assert code == 1
    assert "Bad token" in err
    assert "abc123" not in out + err


# --- inspect and map -------------------------------------------------------------------------


def test_inspect_shows_objects_fields_and_matches(run: Run, tmp_path: Path) -> None:
    code, out, _ = run("inspect")
    assert code == 0
    assert "Written to" in out
    assert "This Vault has 8 objects" in out
    assert "milestone__v" in run("inspect", "--all")[1]

    code, out, _ = run("inspect", "--object", "Subject")
    assert code == 0
    assert "enrollment_start_date" in out
    assert "Choices: Pre Screening" in out
    assert "visit_date__v" not in out

    out = run("inspect", "--search", "withdrawn")[1]
    assert "subject_status__clin" in out
    assert "enrolled_date__v" not in out
    assert "No field matches" in run("inspect", "--search", "zzz")[1]


def test_inspect_json_and_csv(run: Run, tmp_path: Path) -> None:
    objects = json.loads(run("inspect", "--format", "json")[1])
    assert (objects["resource"], objects["count"]) == ("veeva_objects", 6)
    assert objects["items"][0]["access"] == ["read", "edit", "create"]
    assert json.loads(run("inspect", "--all", "--format", "json")[1])["count"] == 8

    code, out, err = run("inspect", "--all", "--output", "fields.csv")
    assert code == 0, err
    assert out == ""
    assert "Saved" in err
    lines = (tmp_path / "fields.csv").read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("object,objectLabel,field")
    assert any("enrolled__v = Enrolled" in line for line in lines)

    out = run("inspect", "--search", "zzz", "--output", "none.csv", "--format", "json")[1]
    assert json.loads(out)["items"] == []


def test_inspect_explains_unknown_objects_and_flags(run: Run) -> None:
    code, _, err = run("inspect", "--object", "subject__clinn")
    assert code == 1
    assert "Did you mean: subject__clin" in err
    code, _, err = run("inspect", "--vault-dns", SIMULATED_DNS)
    assert code == 1
    assert "together" in err


def test_inspect_a_vault_before_setup(run: Run, real_vault: SimulatedVault, mapping: str) -> None:
    flags = ("--vault-dns", SIMULATED_DNS, "--vault-id", str(SIMULATED_VAULT_ID))
    code, out, err = run("inspect", *flags, "--format", "json", "--object", "subject__clin")
    assert code == 0, err
    assert all(row["mappedFrom"] is None for row in json.loads(out)["items"])

    out = run("inspect", *flags, "--config", mapping, "--search", "enrolled date")[1]
    assert "enrollment_start_date" in out
    config = load_config(Path(mapping))
    config.vault_id = 1
    save_config(config, Path(mapping))
    out = run("inspect", *flags, "--config", mapping, "--search", "enrolled date")[1]
    assert "enrollment_start_date" not in out
    assert real_vault.writes == []


def test_inspect_reports_what_it_cannot_read(
    run: Run, real_vault: SimulatedVault, mapping: str
) -> None:
    del real_vault.schema["visit_def__v"]
    code, _, err = run("inspect", "--config", mapping)
    assert code == 0
    assert "Not available: visit_def__v" in err


def test_map_reviews_and_changes_in_simulation(run: Run) -> None:
    code, out, _ = run("map")
    assert code == 0
    assert "Suggested: Subject OID (subject_oid__c), same label." in out
    assert "Sites matched: 1 of 1" in out
    assert "--edit" in out
    assert "North Site" not in out
    assert "North Site" in run("map", "--all")[1]

    change = ("--set", "subjects.subject_oid__c=subject_oid")
    assert "not saved" in run("map", *change)[2]
    code, out, _ = run("map", *change, "--format", "json")
    assert code == 0
    items = {(i["section"], i["key"]): i for i in json.loads(out)["items"]}
    assert items["subjects", "subject_oid"]["vault"] == "subject_oid__c"
    assert items["visits", "end_date"]["suggestion"] == "visit_end_date__c"


def test_map_flags_save_only_valid_changes(
    run: Run, real_vault: SimulatedVault, mapping: str
) -> None:
    before = Path(mapping).read_text(encoding="utf-8")
    code, _, err = run(
        "map", "--config", mapping, "--remove", "status.Withdrawn", "--set", "site.102=Nowhere"
    )
    assert code == 1
    assert "no 'Nowhere'" in err
    assert Path(mapping).read_text(encoding="utf-8") == before

    code, _, err = run(
        "map", "--config", mapping, "--remove", "status.Withdrawn",
        "--set", "status.Closed=complete", "--constant", "subjects.screened_date__v=2026-01-01",
    )  # fmt: skip
    assert code == 0, err
    assert "Saved" in err
    config = load_config(Path(mapping))
    assert config.status_map["Closed"] == "complete__v"
    assert "Withdrawn" not in config.status_map
    assert config.subjects.constants == {"screened_date__v": "2026-01-01"}
    assert real_vault.writes == []


def test_map_edit_asks_and_saves_after_confirming(
    run: Run, real_vault: SimulatedVault, mapping: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "needs a terminal" in run("map", "--edit", "--config", mapping)[2]
    answer(monkeypatch, "1", "", "n")
    assert "Nothing was saved" in run("map", "--edit", "--config", mapping)[2]
    assert "subject_oid__c" not in load_config(Path(mapping)).subjects.fields

    questions = answer(monkeypatch, "99", "1", "visit end date", "y")
    code, out, err = run("map", "--edit", "--config", mapping)
    assert code == 0, out + err
    assert "no '99' that fits" in err
    assert questions[-1].startswith("Save the changes")
    config = load_config(Path(mapping))
    assert config.subjects.fields["subject_oid__c"] == "subject_oid"
    assert config.visits is not None
    assert config.visits.fields["visit_end_date__c"] == "end_date"

    assert "Everything is matched" in run("map", "--edit", "--config", mapping)[1]


def test_map_edit_can_clear_and_shows_long_lists(
    run: Run, real_vault: SimulatedVault, mapping: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = load_config(Path(mapping))
    config.status_map = {"Enrolled": "gone__v"}
    save_config(config, Path(mapping))
    for number in range(20):
        real_vault.add("site__v", name__v=f"Extra {number}", study__v="0ST000000000001")
    rows = real_vault.records["site__v"]
    next(row for row in rows.values() if row["name__v"] == "North Site")["name__v"] = "Site 9"
    # Subject OID, end date, status, then the Site.
    answer(monkeypatch, "", "", "-", "Extra 3", "y")

    code, out, err = run("map", "--edit", "--config", mapping)

    assert code == 0, err
    assert "Now: gone__v" in out
    assert "more. Type a name" in out
    assert "(left alone)" in out
    config = load_config(Path(mapping))
    assert config.status_map == {"Enrolled": ""}
    assert rows[config.site_map["102"]]["name__v"] == "Extra 3"
    assert run("sync", "--config", mapping)[0] == 0


def test_setup_finds_older_object_names_and_clear_replacements(
    run: Run, real_vault: SimulatedVault, mapping: str
) -> None:
    schema = real_vault.schema
    schema["subject__v"] = schema.pop("subject__clin")
    real_vault.records["subject__v"] = {}
    for reference in schema["visit__v"]["relationships"]:
        if reference["object"]["name"] == "subject__clin":
            reference["object"]["name"] = "subject__v"
    enrolled = next(f for f in schema["subject__v"]["fields"] if f["name"] == "enrolled_date__v")
    enrolled.update(name="enrollment__c", label="Enrollment Date")

    flags = (*FLAGS, "--vault-study", "Simulated Study", "--config", mapping, "--replace")
    code, out, err = run("setup", *flags)
    assert code == 0, out + err
    assert "Using enrollment__c instead of enrolled_date__v" in err
    assert "more to look at" in err
    config = load_config(Path(mapping))
    assert config.subjects.object_name == "subject__v"
    assert config.subjects.fields["enrollment__c"] == "enrollment_start_date"

    del schema["visit__v"]
    assert "Visits are left out" in run("setup", *flags)[2]
    assert load_config(Path(mapping)).visits is None
    schema["custom__c"] = schema.pop("subject__v")
    code, _, err = run("setup", *flags)
    assert code == 1
    assert "--subject-object" in err
    real_vault.records["custom__c"] = {}
    code, _, err = run("setup", *flags, "--subject-object", "custom__c", "--visit-object", "Site")
    assert code == 1
    assert "no single object called 'Site'" in err
    assert run("setup", *flags, "--subject-object", "custom__c")[0] == 0


def test_setup_works_without_permission_to_list_objects(
    run: Run, real_vault: SimulatedVault, monkeypatch: pytest.MonkeyPatch, mapping: str
) -> None:
    def refuse(_self: Any) -> Any:
        raise VeevaApiError("INSUFFICIENT_ACCESS", "No access.")

    monkeypatch.setattr(veeva_cli.VeevaClient, "objects", refuse, raising=False)
    monkeypatch.setattr("imednet_workflows.veeva.client.VeevaClient.objects", refuse)
    flags = (*FLAGS, "--vault-study", "Simulated Study", "--config", mapping, "--replace")
    code, _, err = run("setup", *flags)
    assert code == 0
    assert "Could not list this Vault's objects: No access." in err


# --- veeva auth and secret redaction ---------------------------------------------------------


def _run_raw(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    capsys.readouterr()
    code = 0
    try:
        cli.app(list(argv))
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else int(exc.code is not None)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_veeva_auth_login_status_logout_and_profile_scoped_sync(
    capsys: pytest.CaptureFixture[str],
    run: Run,
    real_vault: SimulatedVault,
    mapping: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from cryptography.fernet import Fernet

    vault_file = tmp_path / "veeva-credentials.enc"
    config_toml = tmp_path / "imednet-config.toml"
    config_toml.write_text(
        '[profiles.staging]\nsimulation_mode = true\n\n[profiles.prod]\nsimulation_mode = true\n',
        encoding="utf-8",
    )
    key = Fernet.generate_key().decode("ascii")
    secret_pw = "vault-super-secret-pw"  # noqa: S105  # pragma: allowlist secret

    monkeypatch.delenv("IMEDNET_VEEVA_ACCESS_TOKEN", raising=False)
    monkeypatch.setenv("IMEDNET_CONFIG_FILE", str(config_toml))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VEEVA_VAULT_PATH", str(vault_file))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", key)
    monkeypatch.setenv("IMEDNET_PROFILE", "staging")

    # Save credentials for profile 'staging' via stdin (no secret on command line).
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO(f"{secret_pw}\n"))
    code, out, err = _run_raw(
        capsys,
        "veeva",
        "auth",
        "login",
        "--config",
        mapping,
        "--username",
        "staging-user",
        "--password-stdin",
        "--format",
        "json",
    )
    assert code == 0, err
    login_doc = json.loads(out)
    assert login_doc["resource"] == "veeva_auth"
    assert login_doc["items"][0]["stored"] is True
    assert login_doc["items"][0]["profile"] == "staging"
    assert login_doc["items"][0]["vault_id"] == SIMULATED_VAULT_ID
    assert secret_pw not in out
    assert secret_pw not in err

    # Inspect status without exposing secrets.
    code, out, err = _run_raw(
        capsys,
        "veeva",
        "auth",
        "status",
        "--config",
        mapping,
        "--format",
        "json",
    )
    assert code == 0, err
    status_item = json.loads(out)["items"][0]
    assert status_item["active_source"] == "vault"
    assert status_item["auth_mode"] == "password"
    assert status_item["store_state"] == "configured"
    assert secret_pw not in out

    # Sync under 'staging' reuses stored credentials without prompting.
    monkeypatch.setattr(veeva_cli, "_can_prompt", lambda _options: False)
    code, out, err = run("sync", "--config", mapping)
    assert code == 0, err

    # Switching to 'prod' profile cannot reuse 'staging' credentials.
    monkeypatch.setenv("IMEDNET_PROFILE", "prod")
    code, _, err = run("sync", "--config", mapping)
    assert code == 1
    assert "imednet veeva auth login" in err

    # Logout clears 'staging' credentials.
    monkeypatch.setenv("IMEDNET_PROFILE", "staging")
    code, out, err = _run_raw(
        capsys,
        "veeva",
        "auth",
        "logout",
        "--config",
        mapping,
        "--format",
        "json",
    )
    assert code == 0, err
    assert json.loads(out)["items"][0]["cleared"] is True
    assert not vault_file.exists()


def test_cli_redacts_interactive_password_and_runtime_session_token_in_errors(
    run: Run,
    real_vault: SimulatedVault,
    mapping: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from imednet_workflows.veeva import VeevaError

    monkeypatch.delenv("IMEDNET_VEEVA_ACCESS_TOKEN", raising=False)
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "none")

    interactive_pw = "interactive-pw-998877"  # noqa: S105  # pragma: allowlist secret
    runtime_session = "simulated-session"

    answer(monkeypatch, "me")
    monkeypatch.setattr(veeva_cli.getpass, "getpass", lambda _prompt: interactive_pw)

    def boom(self: Any, *_args: Any, **_kwargs: Any) -> Any:
        # Force login so runtime_session is acquired, then leak both secrets in error text.
        self.client.login()
        raise VeevaError(f"Simulated failure leaking {interactive_pw} and {runtime_session}")

    monkeypatch.setattr("imednet_workflows.veeva.connector.VeevaConnector.plan", boom)

    code, out, err = run("sync", "--config", mapping)
    assert code == 1
    combined = out + err
    assert interactive_pw not in combined
    assert runtime_session not in combined
    assert "********" in combined
