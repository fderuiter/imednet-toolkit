"""Tests for reading a Vault's setup and for the mapping editor, offline."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from imednet.errors import ConfigurationError
from imednet.models.sites import Site
from imednet.models.subjects import Subject
from imednet.models.visits import Visit
from imednet_workflows.veeva import (
    MappingEditor,
    MappingError,
    MappingItem,
    MappingState,
    SourceData,
    VeevaConnector,
    connector_objects,
    field_rows,
    inspect_vault,
    load_config,
)
from imednet_workflows.veeva.client import ObjectSummary, VeevaApiError
from imednet_workflows.veeva.config import OBJECT_TYPE_FIELD
from imednet_workflows.veeva.discovery import describe_limits, resolve_object
from imednet_workflows.veeva.simulation import SimulatedVault, simulated_config

SOURCE = SourceData(
    sites=[
        Site(site_id=1, site_name="Boston"),
        Site(site_id=2, site_name="Chicago General"),
        Site(site_id=3, site_name="Denver"),
        Site(site_id=None, site_name="No ID"),
    ],
    subjects=[
        Subject(subject_id=1, subject_key="S1", site_id=1, subject_status="Enrolled"),
        Subject(subject_id=2, subject_key="S2", site_id=2, subject_status="Closed"),
    ],
    visits=[
        Visit(visit_id=1, subject_id=1, interval_name="Baseline"),
        Visit(visit_id=2, subject_id=1, interval_name="Week 4"),
    ],
)


@pytest.fixture
def vault() -> SimulatedVault:
    vault = SimulatedVault()
    study = {"study__v": "0ST000000000001"}
    vault.add("site__v", id="S1", name__v="boston", **study)
    vault.add("site__v", id="S2", name__v="Chicago Gen. Hospital", **study)
    vault.add("visit_def__v", id="D1", name__v="Baseline", **study)
    vault.add("visit_def__v", id="D2", name__v="Week 04", **study)
    return vault


@pytest.fixture
def editor(vault: SimulatedVault) -> MappingEditor:
    return MappingEditor(VeevaConnector(vault.client(), simulated_config("STUDY")), SOURCE)


def item(editor: MappingEditor, section: str, key: str) -> MappingItem:
    (found,) = [i for i in editor.review() if (i.section, i.key) == (section, key)]
    return found


def add_field(vault: SimulatedVault, object_name: str, name: str, **extra: Any) -> None:
    field = {"name": name, "label": name, "type": "String", "editable": True, **extra}
    vault.schema[object_name]["fields"].append(field)


def refuse(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    def fail(*_args: Any) -> Any:
        raise VeevaApiError("INSUFFICIENT_ACCESS", "No access.")

    for name in names:
        monkeypatch.setattr(f"imednet_workflows.veeva.client.VeevaClient.{name}", fail)


# --- setup of the Vault ----------------------------------------------------------------------


def test_client_reads_objects_types_and_permissions(vault: SimulatedVault) -> None:
    with vault.client() as client:
        assert [o.label for o in client.objects()][:2] == ["Country", "Milestone"]
        (kind,) = client.object_types()["subject__clin"]
        assert (kind.default, kind.fields["name__v"]) == (True, True)
        assert client.permissions("site__v")["delete"] is False
        assert client.describe("subject__clin").label == "Subject"


def test_inactive_fields_are_not_offered(vault: SimulatedVault, editor: MappingEditor) -> None:
    add_field(vault, "subject__clin", "old__c", label="Subject OID", status=["inactive__v"])

    values = [c.value for c in item(editor, "subjects", "subject_oid").choices]
    assert "subject_oid__c" in values
    assert "old__c" not in values


def test_inspect_describes_fields_for_a_spreadsheet(vault: SimulatedVault) -> None:
    config = simulated_config("STUDY")
    config.subjects.constants = {"screened_date__v": "2026-01-01"}
    setup = inspect_vault(vault.client(), connector_objects(config))
    subject = next(o for o in setup.objects if o.meta.name == "subject__clin")
    rows = {row["field"]: row for row in field_rows(subject, config)}

    assert rows["edc_id__v"]["mappedFrom"] == "connector key"
    assert rows["screened_date__v"]["mappedFrom"] == "fixed value: 2026-01-01"
    assert rows["subject_oid__c"]["custom"] is True
    assert rows["subject_status__clin"]["values"]["enrolled__v"] == "Enrolled"
    assert rows["name__v"]["requiredForTypes"] == ["Base Subject"]
    assert describe_limits(rows["site__v"]) == "Links to site__v"
    many = {**rows["name__v"], "values": {str(n): f"V{n}" for n in range(9)}}
    assert describe_limits(many).endswith("V5 and 3 more")


def test_inspect_continues_without_every_permission(
    vault: SimulatedVault, monkeypatch: pytest.MonkeyPatch
) -> None:
    refuse(monkeypatch, "object_types", "permissions", "picklist")
    setup = inspect_vault(vault.client(), {"subject__clin": None, "gone__c": None})

    assert list(setup.missing) == ["gone__c"]
    assert len(setup.notes) == 2
    assert setup.objects[0].permissions is None
    assert setup.objects[0].types == ()


def test_inspect_reuses_connector_caches_and_skips_permissions(vault: SimulatedVault) -> None:
    config = simulated_config("STUDY")
    objects = connector_objects(config)
    connector = VeevaConnector(vault.client(), config)

    for name in objects:
        meta = connector.describe(name)
        connector.types(name)
        for field in meta.fields.values():
            if field.picklist:
                connector.picklist(field.picklist)

    vault.requests.clear()
    setup = inspect_vault(
        connector.client,
        objects,
        connector=connector,
        include_permissions=False,
    )

    assert vault.requests == []
    assert [item.meta.name for item in setup.objects] == list(objects)
    assert all(item.permissions is None for item in setup.objects)
    subject = next(item for item in setup.objects if item.meta.name == "subject__clin")
    assert [kind.label for kind in subject.types] == ["Base Subject"]
    assert subject.picklists["subject_status__clin"]["enrolled__v"] == "Enrolled"


def test_inspect_with_connector_preserves_api_error_handling(
    vault: SimulatedVault, monkeypatch: pytest.MonkeyPatch
) -> None:
    connector = VeevaConnector(vault.client(), simulated_config("STUDY"))
    refuse(monkeypatch, "picklist")

    setup = inspect_vault(
        connector.client,
        {"subject__clin": None, "gone__c": None},
        connector=connector,
        include_permissions=False,
    )

    assert list(setup.missing) == ["gone__c"]
    assert "does not exist" in setup.missing["gone__c"]
    assert any("Picklist subject_status__clin could not be read" in note for note in setup.notes)
    assert len(setup.objects) == 1
    assert setup.objects[0].permissions is None
    assert setup.objects[0].picklists == {"subject_status__clin": {}}


def test_objects_are_found_for_a_vault_without_a_mapping() -> None:
    catalog = [ObjectSummary("subject__v", "Subject", True, False)]
    assert connector_objects(None, catalog)["subject__v"] == "Written to"
    assert resolve_object(catalog, "subject") == "subject__v"
    with pytest.raises(ConfigurationError, match="no single object called 'zzz'\\.$"):
        resolve_object(catalog, "zzz")
    config = simulated_config("STUDY")
    config.visits = None
    assert "visit_def__v" not in connector_objects(config)


# --- review ----------------------------------------------------------------------------------


def test_review_covers_fields_statuses_sites_and_intervals(editor: MappingEditor) -> None:
    assert item(editor, "subjects", "enrollment_start_date").state is MappingState.OK
    assert item(editor, "subjects", "subject_id").state is MappingState.UNUSED
    oid = item(editor, "subjects", "subject_oid")
    assert (oid.state, oid.suggestion and oid.suggestion.value) == (
        MappingState.REVIEW,
        "subject_oid__c",
    )

    closed = item(editor, "status", "Closed")
    assert closed.state is MappingState.FIX
    assert closed.note == "1 Subject with this status cannot sync."
    assert closed.suggestion is None
    assert len(closed.choices) == 6

    assert item(editor, "site", "1").note == "Matched by name."
    chicago = item(editor, "site", "2")
    assert chicago.state is MappingState.FIX
    assert "1 Subject cannot sync" in chicago.note
    assert chicago.suggestion is not None
    assert chicago.suggestion.value == "S2"
    assert item(editor, "site", "3").state is MappingState.UNUSED

    week = item(editor, "interval", "Week 4")
    assert week.state is MappingState.REVIEW
    assert week.suggestion is not None
    assert week.suggestion.label == "Week 04"


def test_review_agrees_with_what_a_sync_does(editor: MappingEditor) -> None:
    connector = editor.connector
    blocked = {c.subject_label for c in connector.plan(SOURCE).changes if c.reason}
    assert blocked == {"S2"}

    editor.assign("status.closed=")
    editor.assign("site.Chicago General=chicago gen. hospital")
    editor.assign("interval.Week 4=D2")
    assert not [i for i in editor.review() if i.state is MappingState.FIX]
    plan = connector.plan(SOURCE)
    assert plan.counts["blocked"] == 0
    assert plan.warnings == []


def test_review_flags_broken_entries(vault: SimulatedVault, editor: MappingEditor) -> None:
    config = editor.config
    config.subjects.fields["gone__c"] = "site_name"
    config.subjects.constants = {"missing__c": "x"}
    config.status_map["Enrolled"] = "typo__v"
    config.site_map["1"] = "NOPE"
    vault.add("site__v", id="S9", name__v="Denver", study__v="0ST000000000001")
    vault.add("site__v", id="S8", name__v="Denver", study__v="0ST000000000001")

    assert "does not exist" in item(editor, "subjects", "site_name").note
    assert item(editor, "constants.subjects", "missing__c").state is MappingState.FIX
    assert "no status 'typo__v'" in item(editor, "status", "Enrolled").note
    assert "NOPE was not found" in item(editor, "site", "1").note
    assert item(editor, "site", "3").suggestion is not None


def test_review_without_visits_definitions_or_status(
    vault: SimulatedVault, editor: MappingEditor
) -> None:
    vault.schema["visit__v"]["relationships"] = [
        r for r in vault.schema["visit__v"]["relationships"] if r["field"] != "visit_def__v"
    ]
    del editor.config.subjects.fields["subject_status__clin"]
    sections = {i.section for i in editor.review()}
    assert sections == {"subjects", "visits", "site"}
    with pytest.raises(ConfigurationError, match="Map subject_status"):
        editor.assign("status.Closed=enrolled__v")
    editor.config.visits = None
    assert {i.section for i in editor.review()} == {"subjects", "site"}
    with pytest.raises(ConfigurationError, match="does not sync Visits"):
        editor.assign("visits.name__v=interval_name")


def test_required_fields_and_required_definitions(
    vault: SimulatedVault, editor: MappingEditor
) -> None:
    add_field(vault, "subject__clin", "consented__c", type="Boolean", required=True)
    add_field(vault, "subject__clin", "size__c", type="Number", required=True)
    add_field(vault, "subject__clin", "code__c", required=True, max_length=3)
    fields = {f["name"]: f for f in vault.schema["subject__clin"]["fields"]}
    fields["subject_oid__c"]["required"] = True
    fields = {f["name"]: f for f in vault.schema["visit__v"]["fields"]}
    fields["visit_def__v"]["required"] = True

    assert item(editor, "subjects", "subject_oid").note == "Vault requires this field."
    assert item(editor, "interval", "Week 4").state is MappingState.FIX
    consent = item(editor, "constants.subjects", "consented__c")
    editor.choose(consent, "yes")
    editor.assign_constant("subjects.size__c=12")
    editor.assign_constant("subjects.code__c=ABC")
    assert editor.config.subjects.constants == {
        "consented__c": True,
        "size__c": 12,
        "code__c": "ABC",
    }
    consent = item(editor, "constants.subjects", "consented__c")
    assert (consent.state, consent.target_label) == (MappingState.OK, "Yes")
    editor.choose(consent, None)
    assert "consented__c" not in editor.config.subjects.constants
    with pytest.raises(ConfigurationError, match="up to 3"):
        editor.assign_constant("subjects.code__c=ABCD")
    with pytest.raises(ConfigurationError, match="read-only"):
        editor.assign_constant("subjects.nope__c=1")
    with pytest.raises(ConfigurationError, match="already filled in"):
        editor.assign_constant("subjects.name__v=x")


# --- object types ----------------------------------------------------------------------------


@pytest.fixture
def two_types(monkeypatch: pytest.MonkeyPatch, vault: SimulatedVault) -> Iterator[None]:
    original = vault._route_setup

    def route(request: Any, path: str) -> Any:
        answer = original(request, path)
        if path == "/configuration/Objecttype":
            answer["data"].append(
                {
                    "name": "healthy__c",
                    "object": "subject__clin",
                    "label": "Healthy Volunteer",
                    "active": True,
                    "type_fields": [
                        {"name": n, "required": n == "screened_date__v"}
                        for n in ("name__v", "edc_id__v", "subject_status__clin")
                    ]
                    + [{"name": "screened_date__v", "required": True}],
                }
            )
        return answer

    monkeypatch.setattr(vault, "_route_setup", route)
    yield


@pytest.mark.usefixtures("two_types")
def test_object_types_decide_the_fields(editor: MappingEditor) -> None:
    connector = editor.connector
    choice = item(editor, "constants.subjects", OBJECT_TYPE_FIELD)
    assert "default type, Base Subject" in choice.note
    assert connector.check() == []

    editor.choose(choice, "Healthy Volunteer")
    assert editor.config.subjects.constants == {OBJECT_TYPE_FIELD: "healthy__c"}
    messages = " ".join(i.message for i in connector.check())
    assert "enrolled_date__v is not used by the object type 'Healthy Volunteer'" in messages
    assert "screened_date__v (Screened Date) is required" in messages
    enrolled = item(editor, "subjects", "enrollment_start_date")
    assert enrolled.state is MappingState.REVIEW
    created = next(c for c in connector.plan(SOURCE).changes if c.action == "create")
    assert created.values[OBJECT_TYPE_FIELD] == "healthy__c"

    editor.config.subjects.constants[OBJECT_TYPE_FIELD] = "gone__c"
    with pytest.raises(MappingError, match="no active object type 'gone__c'"):
        connector.plan(SOURCE)
    editor.config.subjects.constants = {"object_type__v": "V0T1"}
    assert connector.record_type(editor.config.subjects) is None


def test_types_are_optional(editor: MappingEditor, monkeypatch: pytest.MonkeyPatch) -> None:
    refuse(monkeypatch, "object_types")
    assert editor.connector.check() == []
    assert editor.review()


# --- edit ------------------------------------------------------------------------------------


def test_choose_replaces_or_clears_a_field(editor: MappingEditor) -> None:
    fields = editor.config.subjects.fields
    editor.choose(item(editor, "subjects", "enrollment_start_date"), "Screened Date")
    assert "enrolled_date__v" not in fields
    assert fields["screened_date__v"] == "enrollment_start_date"
    editor.choose(item(editor, "subjects", "enrollment_start_date"), None)
    assert "screened_date__v" not in fields
    editor.choose(item(editor, "status", "Closed"), None)
    assert editor.config.status_map["Closed"] == ""
    editor.choose(item(editor, "site", "2"), "S2")
    editor.choose(item(editor, "site", "2"), None)
    assert editor.config.site_map == {}


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("subjects", "Cannot read"),
        ("study.name=x", "Cannot read"),
        ("subjects.name__v=password", "is not an iMednet value"),
        ("subjects.enrolled_date__v=subject_key", "cannot hold 'subject_key'"),
        ("subjects.edc_id__v=subject_key", "holds the connector's own key"),
        ("subjects.enroled_date__v=enrollment_start_date", "Did you mean: enrolled_date__v"),
        ("status.Closed=Shut", "no 'Shut'"),
        ("site.99=S1", "No single iMednet Site"),
        ("interval.Week 9=D1", "no Visits for the interval"),
    ],
)
def test_bad_settings_are_refused(editor: MappingEditor, text: str, message: str) -> None:
    before = editor.config.model_dump()
    with pytest.raises(ConfigurationError, match=message):
        editor.assign(text)
    assert editor.config.model_dump() == before


def test_ambiguous_names_need_an_id(vault: SimulatedVault, editor: MappingEditor) -> None:
    vault.add("site__v", id="S9", name__v="Boston", study__v="0ST000000000001")
    assert "2 Vault records have this name" in item(editor, "site", "1").note
    with pytest.raises(ConfigurationError, match="more than once. Pass one of: S1, S9"):
        editor.assign("site.1=Boston")
    editor.assign("site.1=S9")
    assert item(editor, "site", "1").state is MappingState.OK


def test_remove_and_bad_constants(editor: MappingEditor) -> None:
    editor.assign("site.2=S2")
    for entry in ("site.2", "subjects.enrolled_date__v", "status.Enrolled"):
        editor.remove(entry)
        with pytest.raises(ConfigurationError, match="no entry"):
            editor.remove(entry)
    with pytest.raises(ConfigurationError, match="no entry"):
        editor.remove("nothing.here")
    with pytest.raises(ConfigurationError, match=r"subjects\.FIELD=VALUE"):
        editor.assign_constant("status.a=b")


def test_unreadable_picklist_still_accepts_a_status(
    vault: SimulatedVault, editor: MappingEditor
) -> None:
    status = next(
        f for f in vault.schema["subject__clin"]["fields"] if f["name"] == "subject_status__clin"
    )
    del status["picklist"]
    editor.assign("status.Closed=closed__c")
    assert editor.config.status_map["Closed"] == "closed__c"


def test_save_mapping_writes_the_file(vault: SimulatedVault, tmp_path: Path) -> None:
    config = simulated_config("STUDY")
    config.subjects.constants = {OBJECT_TYPE_FIELD: "base__v"}
    path = tmp_path / "map.json"
    assert VeevaConnector(vault.client(), config, state_path=path).save_mapping() == path
    assert load_config(path) == config
    assert VeevaConnector(vault.client(), config, simulated=True).save_mapping() is None
