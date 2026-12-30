"""An in-memory Vault, so the connector can be tried and tested without a real one.

It answers the same HTTP requests the connector sends to Vault, so ``--simulation`` runs the
real client, planner and writer. Field names follow the standard Clinical Operations data
model, but a real Vault is configurable and will differ.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs

import httpx

from .client import VeevaClient, VeevaCredentials
from .config import VeevaStudyConfig
from .planner import SourceData

SIMULATED_DNS = "simulated-ctms.veevavault.com"
SIMULATED_VAULT_ID = 1000
SIMULATED_STUDY_ID = "0ST000000000001"
COUNTRY_ID = "0SC000000000001"
STATUS_PICKLIST = "subject_status__clin"
STATUSES = {
    "pre_screening__v": "Pre Screening",
    "in_screening__v": "In Screening",
    "screen_failure__v": "Screen Failure",
    "enrolled__v": "Enrolled",
    "withdrawn__v": "Withdrawn",
    "complete__v": "Complete",
}

OBJECT_LABELS = {
    "country__v": "Country",
    "milestone__v": "Milestone",
    "site__v": "Study Site",
    "study__v": "Study",
    "study_country__v": "Study Country",
    "subject__clin": "Subject",
    "visit__v": "Subject Visit",
    "visit_def__v": "Visit Definition",
}

_VQL_RE = re.compile(
    r"^SELECT (?P<cols>[\w, ]+) FROM (?P<obj>\w+)(?: WHERE (?P<field>\w+) = '(?P<value>\w+)')?$"
)

Row = dict[str, Any]


def _field(name: str, kind: str = "String", **extra: Any) -> Row:
    label = name.rsplit("__", 1)[0].replace("_", " ").title()
    return {"name": name, "label": label, "type": kind, "editable": True, **extra}


def _reference(name: str, target: str | None = None) -> tuple[Row, Row]:
    link = {
        "field": name,
        "relationship_type": "reference_outbound",
        "object": {"name": target or name},
    }
    return _field(name, "Object"), link


def _object(fields: list[Row], *references: tuple[Row, Row]) -> Row:
    standard = [
        _field("id", editable=False),
        _field("name__v", required=True, max_length=128),
        *fields,
    ]
    return {
        "fields": [*standard, *(ref[0] for ref in references)],
        "relationships": [ref[1] for ref in references],
    }


def _schema() -> dict[str, Row]:
    edc_id = _field("edc_id__v", unique=True, max_length=150)
    study = _reference("study__v")
    country = _reference("study_country__v")
    site = _reference("site__v")
    return {
        "country__v": _object([]),
        "milestone__v": _object([_field("planned_finish_date__v", "Date")], study),
        "study__v": _object([]),
        "study_country__v": _object([], study),
        "site__v": _object([], study, country),
        "visit_def__v": _object([], study),
        "subject__clin": _object(
            [
                edc_id,
                _field("subject_status__clin", "Picklist", picklist=STATUS_PICKLIST),
                _field("enrolled_date__v", "Date"),
                _field("screened_date__v", "Date"),
                _field("subject_oid__c", label="Subject OID", max_length=100, source="custom"),
            ],
            study,
            country,
            site,
        ),
        "visit__v": _object(
            [
                edc_id,
                _field("visit_date__v", "Date"),
                _field("planned_date__v", "Date"),
                _field("visit_end_date__c", "Date", source="custom"),
            ],
            study,
            country,
            site,
            _reference("subject__v", "subject__clin"),
            _reference("visit_def__v"),
        ),
    }


class SimulatedVault:
    """A tiny Vault holding one Study, usable as an ``httpx`` transport."""

    def __init__(self) -> None:
        """Create a Vault with one Study and one Study Country."""
        self.schema = _schema()
        self.records: dict[str, dict[str, Row]] = {name: {} for name in self.schema}
        self.requests: list[tuple[str, str]] = []
        self.add("study__v", id=SIMULATED_STUDY_ID, name__v="Simulated Study")
        self.add("study_country__v", id=COUNTRY_ID, study__v=SIMULATED_STUDY_ID, name__v="US")

    @classmethod
    def for_source(cls, source: SourceData) -> SimulatedVault:
        """Build a Vault that already has the Study's Sites, visits schedule and one Subject."""
        vault = cls()
        parents = {"study__v": SIMULATED_STUDY_ID, "study_country__v": COUNTRY_ID}
        sites = {
            site.site_id: vault.add("site__v", name__v=site.site_name, **parents)
            for site in source.sites
        }
        for name in dict.fromkeys(v.interval_name for v in source.visits if v.interval_name):
            vault.add("visit_def__v", name__v=name, study__v=SIMULATED_STUDY_ID)
        first = next((s for s in source.subjects if s.site_id in sites), None)
        if first is not None:
            vault.add(
                "subject__clin",
                name__v=first.subject_key,
                site__v=sites[first.site_id],
                subject_status__clin=["in_screening__v"],
                **parents,
            )
        return vault

    def add(self, object_name: str, **values: Any) -> str:
        """Store a record and return its ID."""
        table = self.records[object_name]
        number = sum(len(rows) for rows in self.records.values())
        record_id = str(values.pop("id", f"V{number:014d}"))
        table[record_id] = {"id": record_id, **values}
        return record_id

    @property
    def writes(self) -> list[tuple[str, str]]:
        """Return the requests that tried to change records."""
        return [
            (method, path)
            for method, path in self.requests
            if "/vobjects/" in path and method != "GET"
        ]

    def client(self) -> VeevaClient:
        """Return a client connected to this Vault."""
        return VeevaClient(
            SIMULATED_DNS,
            SIMULATED_VAULT_ID,
            VeevaCredentials(username="simulated", password="simulated"),  # noqa: S106  # pragma: allowlist secret
            transport=httpx.MockTransport(self.handle),
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer one HTTP request."""
        path = re.sub(r"^/api/v[\d.]+", "", request.url.path)
        self.requests.append((request.method, path))
        payload = self._route(request, path)
        return httpx.Response(200, json={"responseStatus": "SUCCESS", **payload})

    def _route(self, request: httpx.Request, path: str) -> Row:
        name = path.rsplit("/", 1)[-1]
        if path == "/auth":
            return {
                "sessionId": "simulated-session",
                "vaultId": SIMULATED_VAULT_ID,
                "vaultIds": [{"id": SIMULATED_VAULT_ID, "url": f"https://{SIMULATED_DNS}/api"}],
            }
        if path == "/query":
            return self._query(parse_qs(request.content.decode())["q"][0])
        if path == f"/objects/picklists/{STATUS_PICKLIST}":
            return {"picklistValues": [{"name": k, "label": v} for k, v in STATUSES.items()]}
        if path == "/session":
            return {}
        return self._route_setup(request, path) or self._route_object(request, path, name)

    def _route_setup(self, request: httpx.Request, path: str) -> Row | None:
        """Answer questions about the Vault's setup. Each object has one type with all fields."""
        if path == "/objects/users/me/permissions":
            wanted = request.url.params["filter"].removeprefix("name__v::")
            allowed = {"read": True, "edit": True, "create": True, "delete": False}
            return {"data": [{"name__v": wanted, "permissions": allowed}]}
        if path == "/metadata/vobjects":
            return {
                "objects": [
                    {
                        "name": name,
                        "label": OBJECT_LABELS.get(name, name),
                        "source": "standard",
                        "status": ["active__v"],
                    }
                    for name in self.schema
                ]
            }
        if path != "/configuration/Objecttype":
            return None
        return {
            "data": [
                {
                    "name": "base__v",
                    "object": name,
                    "label": f"Base {OBJECT_LABELS.get(name, name)}",
                    "active": True,
                    "default_type": True,
                    "type_fields": [
                        {"name": f["name"], "required": bool(f.get("required"))}
                        for f in schema["fields"]
                    ],
                }
                for name, schema in self.schema.items()
            ]
        }

    def _route_object(self, request: httpx.Request, path: str, name: str) -> Row:
        if name not in self.schema:
            return _failure("INVALID_DATA", f"Object [{name}] does not exist.")
        if path.startswith("/metadata/"):
            return {"object": {"label": OBJECT_LABELS.get(name, name), **self.schema[name]}}
        rows = json.loads(request.content)
        return {"data": [self._write(name, row, request.url.params.get("idParam")) for row in rows]}

    def _query(self, vql: str) -> Row:
        match = _VQL_RE.match(vql)
        if match is None or match["obj"] not in self.records:
            return _failure("MALFORMED_URL", f"Unsupported query: {vql}")
        columns = match["cols"].split(", ")
        return {
            "data": [
                {column: row.get(column) for column in columns}
                for row in self.records[match["obj"]].values()
                if match["field"] is None or row.get(match["field"]) == match["value"]
            ]
        }

    def _write(self, name: str, row: Mapping[str, Any], key_field: str | None) -> Row:
        table = self.records[name]
        values = {
            key: [value] if key == "subject_status__clin" else value for key, value in row.items()
        }
        if key_field is None:
            record_id = str(values.pop("id"))
            if record_id not in table:
                return _failure("INVALID_DATA", f"Record [{record_id}] does not exist.")
            table[record_id].update(values)
            return {"responseStatus": "SUCCESS", "data": {"id": record_id}}
        for record in table.values():
            if record.get(key_field) == values[key_field]:
                record.update(values)
                return {"responseStatus": "SUCCESS", "data": {"id": record["id"]}}
        return {"responseStatus": "SUCCESS", "data": {"id": self.add(name, **values)}}


def _failure(error_type: str, message: str) -> Row:
    return {"responseStatus": "FAILURE", "errors": [{"type": error_type, "message": message}]}


def simulated_config(study_key: str) -> VeevaStudyConfig:
    """Return a ready-to-use mapping for the simulated Vault."""
    return VeevaStudyConfig(
        study_key=study_key,
        vault_dns=SIMULATED_DNS,
        vault_id=SIMULATED_VAULT_ID,
        vault_study_id=SIMULATED_STUDY_ID,
        status_map={
            "Screened": "in_screening__v",
            "Enrolled": "enrolled__v",
            "Completed": "complete__v",
            "Withdrawn": "withdrawn__v",
            "Screen Failed": "screen_failure__v",
        },
    )
