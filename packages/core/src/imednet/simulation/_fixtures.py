"""Deterministic seed fixtures and shared helpers for offline simulation state."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

RECORD_ENVELOPE_KEYS = frozenset(
    {
        "data",
        "dateCreated",
        "dateModified",
        "deleted",
        "formId",
        "formKey",
        "intervalId",
        "intervalName",
        "keywords",
        "lastUpdated",
        "reasonForChange",
        "recordData",
        "recordId",
        "recordOid",
        "recordStatus",
        "recordType",
        "role",
        "siteId",
        "siteName",
        "studyKey",
        "subjectId",
        "subjectKey",
        "subjectOid",
        "subjectStatus",
        "user",
        "visitId",
    }
)


def strip_private_keys(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow dictionary copy excluding private ``_``-prefixed keys."""
    return {k: v for k, v in payload.items() if not k.startswith("_")}


def advance_iso_timestamp(raw_iso: str, *, seconds: int = 5) -> str:
    """Advance an ISO-8601 timestamp by *seconds*, returning a UTC ``Z`` string."""
    try:
        parsed = datetime.fromisoformat(raw_iso)
    except ValueError:
        return "2026-01-02T00:00:05Z"
    parsed = parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    return (parsed + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_record_revision(
    *,
    revision_id: int,
    record_entry: dict[str, Any],
    revision_number: int,
    data_revision: int | None = None,
    user: str = "sim_user",
    role: str = "Investigator",
    reason: str = "Record created",
    record_oid: str | None = None,
    subject_oid: str | None = None,
    date_created: str | None = None,
) -> dict[str, Any]:
    """Construct a contract-compliant RecordRevision entry for a record."""
    rec_id = record_entry["recordId"]
    subj_id = record_entry["subjectId"]
    return {
        "studyKey": record_entry["studyKey"],
        "recordRevisionId": revision_id,
        "recordId": rec_id,
        "recordOid": record_oid if record_oid is not None else f"REC-{rec_id}",
        "recordRevision": revision_number,
        "dataRevision": data_revision if data_revision is not None else revision_number,
        "recordStatus": record_entry["recordStatus"],
        "subjectId": subj_id,
        "subjectOid": subject_oid if subject_oid is not None else f"SUBJ-{subj_id}",
        "subjectKey": record_entry["subjectKey"],
        "siteId": record_entry["siteId"],
        "formKey": record_entry["formKey"],
        "intervalId": record_entry["intervalId"],
        "role": role,
        "user": user,
        "reasonForChange": reason,
        "deleted": bool(record_entry.get("deleted", False)),
        "dateCreated": date_created if date_created is not None else record_entry["dateCreated"],
        "lastUpdated": record_entry["lastUpdated"],
    }


def build_initial_fixtures() -> dict[str, Any]:
    """Build a fresh set of seeded clinical EDC entities for SimulationState.reset()."""
    studies: list[dict[str, Any]] = [
        {
            "studyKey": "DEMO-STUDY",
            "studyName": "Demo Oncology Trial",
            "studyDescription": "A simulated Phase II oncology investigation",
            "studyType": "Interventional",
            "sponsorKey": "ACME-SPONSOR",
            "studyId": 1001,
            "dateCreated": "2026-01-01T00:00:00Z",
            "dateModified": "2026-01-01T00:00:00Z",
            "lastUpdated": "2026-01-01T00:00:00Z",
        },
        {
            "studyKey": "MY_STUDY",
            "studyName": "Primary Clinical Trial",
            "studyDescription": "Primary simulated clinical investigation",
            "studyType": "Interventional",
            "sponsorKey": "ACME-SPONSOR",
            "studyId": 1002,
            "dateCreated": "2026-01-01T00:00:00Z",
            "dateModified": "2026-01-01T00:00:00Z",
            "lastUpdated": "2026-01-01T00:00:00Z",
        },
        {
            "studyKey": "STUDY",
            "studyName": "Benchmark Validation Study",
            "studyDescription": "Benchmark simulated study",
            "studyType": "Observational",
            "sponsorKey": "ACME-SPONSOR",
            "studyId": 1003,
            "dateCreated": "2026-01-01T00:00:00Z",
            "dateModified": "2026-01-01T00:00:00Z",
            "lastUpdated": "2026-01-01T00:00:00Z",
        },
    ]

    sites: list[dict[str, Any]] = [
        {
            "siteId": 101,
            "siteName": "SITE",
            "studyKey": "STUDY",
            "siteEnrollmentStatus": "Active",
            "dateCreated": "2026-01-01T00:00:00Z",
            "dateModified": "2026-01-01T00:00:00Z",
            "lastUpdated": "2026-01-01T00:00:00Z",
        },
        {
            "siteId": 102,
            "siteName": "North Site",
            "studyKey": "DEMO-STUDY",
            "siteEnrollmentStatus": "Active",
            "dateCreated": "2026-01-01T00:00:00Z",
            "dateModified": "2026-01-01T00:00:00Z",
            "lastUpdated": "2026-01-01T00:00:00Z",
        },
        {
            "siteId": 103,
            "siteName": "Main Site",
            "studyKey": "MY_STUDY",
            "siteEnrollmentStatus": "Active",
            "dateCreated": "2026-01-01T00:00:00Z",
            "dateModified": "2026-01-01T00:00:00Z",
            "lastUpdated": "2026-01-01T00:00:00Z",
        },
    ]

    subjects: list[dict[str, Any]] = [
        {
            "subjectId": 201,
            "subjectKey": "SUB1",
            "studyKey": "STUDY",
            "siteId": 101,
            "siteName": "SITE",
            "subjectStatus": "Enrolled",
            "deleted": False,
            "keywords": [],
            "dateCreated": "2026-01-05T08:00:00Z",
            "dateModified": "2026-01-05T08:00:00Z",
            "lastUpdated": "2026-01-05T08:00:00Z",
        },
        {
            "subjectId": 202,
            "subjectKey": "SUBJ-001",
            "studyKey": "DEMO-STUDY",
            "siteId": 102,
            "siteName": "North Site",
            "subjectStatus": "Enrolled",
            "deleted": False,
            "keywords": [],
            "dateCreated": "2026-01-05T08:00:00Z",
            "dateModified": "2026-01-05T08:00:00Z",
            "lastUpdated": "2026-01-05T08:00:00Z",
        },
    ]

    forms: list[dict[str, Any]] = [
        {
            "formId": 301,
            "formKey": "F_DM",
            "formName": "Demographics",
            "formType": "Enrollment",
            "studyKey": "STUDY",
            "revision": 1,
            "disabled": False,
            "eproForm": False,
            "allowCopy": False,
            "dateCreated": "2026-01-01T00:00:00Z",
            "dateModified": "2026-01-01T00:00:00Z",
            "lastUpdated": "2026-01-01T00:00:00Z",
        },
        {
            "formId": 302,
            "formKey": "F_VS",
            "formName": "Vital Signs",
            "formType": "Standard",
            "studyKey": "STUDY",
            "revision": 1,
            "disabled": False,
            "eproForm": False,
            "allowCopy": False,
            "dateCreated": "2026-01-01T00:00:00Z",
            "dateModified": "2026-01-01T00:00:00Z",
            "lastUpdated": "2026-01-01T00:00:00Z",
        },
        {
            "formId": 303,
            "formKey": "F_AE",
            "formName": "Adverse Events",
            "formType": "Standard",
            "studyKey": "STUDY",
            "revision": 1,
            "disabled": False,
            "eproForm": False,
            "allowCopy": False,
            "dateCreated": "2026-01-01T00:00:00Z",
            "dateModified": "2026-01-01T00:00:00Z",
            "lastUpdated": "2026-01-01T00:00:00Z",
        },
    ]

    visits: list[dict[str, Any]] = [
        {
            "visitId": 401,
            "studyKey": "STUDY",
            "intervalId": 501,
            "intervalName": "Baseline",
            "subjectId": 201,
            "subjectKey": "SUB1",
            "startDate": "2026-01-10",
            "visitDate": "2026-01-10",
            "deleted": False,
            "dateCreated": "2026-01-10T09:00:00Z",
            "dateModified": "2026-01-10T09:00:00Z",
            "lastUpdated": "2026-01-10T09:00:00Z",
        },
        {
            "visitId": 402,
            "studyKey": "STUDY",
            "intervalId": 502,
            "intervalName": "Follow-Up Month 1",
            "subjectId": 201,
            "subjectKey": "SUB1",
            "startDate": "2026-02-10",
            "visitDate": "2026-02-10",
            "deleted": False,
            "dateCreated": "2026-02-10T09:00:00Z",
            "dateModified": "2026-02-10T09:00:00Z",
            "lastUpdated": "2026-02-10T09:00:00Z",
        },
    ]

    records: list[dict[str, Any]] = [
        {
            "recordId": 601,
            "recordOid": "REC-601",
            "studyKey": "STUDY",
            "subjectKey": "SUB1",
            "subjectId": 201,
            "formId": 301,
            "formKey": "F_DM",
            "visitId": 401,
            "intervalId": 501,
            "siteId": 101,
            "recordType": "Standard",
            "recordStatus": "Complete",
            "recordData": {
                "V_AGE": 45,
                "V_GENDER": "Female",
                "sex": "F",
                "birthDate": "1981-05-14",
                "age": 45,
                "race": "WHITE",
                "ethnicity": "NOT HISPANIC OR LATINO",
            },
            "deleted": False,
            "dateCreated": "2026-01-10T09:30:00Z",
            "dateModified": "2026-01-10T09:30:00Z",
            "lastUpdated": "2026-01-10T09:30:00Z",
        },
        {
            "recordId": 602,
            "recordOid": "REC-602",
            "studyKey": "STUDY",
            "subjectKey": "SUB1",
            "subjectId": 201,
            "formId": 302,
            "formKey": "F_VS",
            "visitId": 401,
            "intervalId": 501,
            "siteId": 101,
            "recordType": "Standard",
            "recordStatus": "Complete",
            "recordData": {
                "V_WEIGHT": 68.5,
                "vsTest": "Weight",
                "vsTestCd": "WEIGHT",
                "vsResult": 68.5,
                "vsUnit": "kg",
                "vsDate": "2026-01-10T09:35:00Z",
            },
            "deleted": False,
            "dateCreated": "2026-01-10T09:35:00Z",
            "dateModified": "2026-01-10T09:35:00Z",
            "lastUpdated": "2026-01-10T09:35:00Z",
        },
        {
            "recordId": 600,
            "recordOid": "REC-600",
            "studyKey": "STUDY",
            "subjectKey": "SUB1",
            "subjectId": 201,
            "formId": 303,
            "formKey": "F_AE",
            "visitId": 401,
            "intervalId": 501,
            "siteId": 101,
            "recordType": "Standard",
            "recordStatus": "Complete",
            "recordData": {
                "aeTerm": "Headache",
                "aeDecod": "HEADACHE",
                "aeSeverity": "2",
                "aeRelationship": "POSSIBLE",
                "aeActionTaken": "NONE",
                "aeOutcome": "RECOVERED",
                "aeSerious": "N",
                "aeStartDate": "2026-01-10T09:25:00Z",
            },
            "deleted": False,
            "dateCreated": "2026-01-10T09:25:00Z",
            "dateModified": "2026-01-10T09:25:00Z",
            "lastUpdated": "2026-01-10T09:25:00Z",
        },
    ]

    queries: list[dict[str, Any]] = [
        {
            "annotationId": 701,
            "studyKey": "STUDY",
            "subjectKey": "SUB1",
            "subjectId": 201,
            "recordId": 601,
            "type": "record",
            "description": "Please verify demographic details.",
            "variable": "V_AGE",
            "queryComments": [
                {
                    "sequence": 1,
                    "closed": False,
                    "comment": "Initial check required",
                    "user": "verifier",
                    "date": "2026-01-12T10:00:00Z",
                }
            ],
        },
        {
            "annotationId": 702,
            "studyKey": "STUDY",
            "subjectKey": "SUB1",
            "subjectId": 201,
            "recordId": 601,
            "type": "question",
            "description": "Check vital sign measurement.",
            "variable": "V_WEIGHT",
            "queryComments": [
                {
                    "sequence": 1,
                    "closed": False,
                    "comment": "Measurement outlier",
                    "user": "verifier",
                    "date": "2026-01-12T10:00:00Z",
                }
            ],
        },
    ]

    intervals: list[dict[str, Any]] = [
        {
            "intervalId": 501,
            "intervalName": "Baseline",
            "studyKey": "STUDY",
            "forms": [
                {
                    "formId": 302,
                    "formKey": "F_VS",
                    "formName": "Vital Signs",
                }
            ],
        }
    ]

    form_names_by_id = {int(f["formId"]): str(f["formName"]) for f in forms}
    variable_specs: tuple[tuple[int, str, str, int, str, str], ...] = (
        (801, "V_AGE", "Number", 301, "F_DM", "Age"),
        (802, "V_GENDER", "Coded", 301, "F_DM", "Gender"),
        (803, "V_WEIGHT", "Float", 302, "F_VS", "Weight"),
        (804, "sex", "Text", 301, "F_DM", "Sex"),
        (805, "birthDate", "Date", 301, "F_DM", "Birth Date"),
        (806, "age", "Number", 301, "F_DM", "Age (Years)"),
        (807, "race", "Text", 301, "F_DM", "Race"),
        (808, "ethnicity", "Text", 301, "F_DM", "Ethnicity"),
        (809, "vsTest", "Text", 302, "F_VS", "Vital Signs Test Name"),
        (810, "vsTestCd", "Text", 302, "F_VS", "Vital Signs Test Short Name"),
        (811, "vsResult", "Float", 302, "F_VS", "Vital Signs Result"),
        (812, "vsUnit", "Text", 302, "F_VS", "Vital Signs Units"),
        (813, "vsDate", "DateTime", 302, "F_VS", "Vital Signs Date"),
        (814, "aeTerm", "Text", 303, "F_AE", "Reported Term for the Adverse Event"),
        (815, "aeDecod", "Text", 303, "F_AE", "Dictionary-Derived Term"),
        (816, "aeSeverity", "Text", 303, "F_AE", "Severity/Intensity"),
        (817, "aeRelationship", "Text", 303, "F_AE", "Causality"),
        (818, "aeActionTaken", "Text", 303, "F_AE", "Action Taken with Study Treatment"),
        (819, "aeOutcome", "Text", 303, "F_AE", "Outcome of Adverse Event"),
        (820, "aeSerious", "Text", 303, "F_AE", "Serious Event"),
        (821, "aeStartDate", "DateTime", 303, "F_AE", "Start Date/Time of Adverse Event"),
    )
    variables: list[dict[str, Any]] = [
        {
            "studyKey": "STUDY",
            "variableId": var_id,
            "variableType": var_type,
            "variableName": var_name,
            "sequence": seq,
            "revision": 1,
            "dateCreated": "2026-01-01T00:00:00Z",
            "dateModified": "2026-01-01T00:00:00Z",
            "formId": form_id,
            "formKey": form_key,
            "formName": form_names_by_id[form_id],
            "blinded": False,
            "deleted": False,
            "disabled": False,
            "lastUpdated": "2026-01-01T00:00:00Z",
            "label": label,
            "variableOid": f"VAR-{var_id}",
        }
        for seq, (var_id, var_name, var_type, form_id, form_key, label) in enumerate(
            variable_specs, start=1
        )
    ]

    users: list[dict[str, Any]] = [
        {
            "userId": "901",
            "login": "sim_user",
            "firstName": "Simulated",
            "lastName": "User",
            "email": "sim@example.com",
            "userActiveInStudy": True,
            "roles": [
                {
                    "roleId": "ROLE-INV",
                    "name": "Investigator",
                    "description": "Principal Investigator",
                    "level": 1,
                    "type": "Study",
                    "inactive": False,
                    "communityId": 1,
                    "dateCreated": [2026, 1, 1, 0, 0, 0, 0],
                    "dateModified": [2026, 1, 1, 0, 0, 0, 0],
                }
            ],
        },
        {
            "userId": "902",
            "login": "sim_admin",
            "firstName": "Study",
            "lastName": "Admin",
            "email": "admin@example.com",
            "userActiveInStudy": True,
            "roles": [
                {
                    "roleId": "ROLE-DM",
                    "name": "Data Manager",
                    "description": "Clinical Data Manager",
                    "level": 2,
                    "type": "Study",
                    "inactive": False,
                    "communityId": 1,
                    "dateCreated": [2026, 1, 1, 0, 0, 0, 0],
                    "dateModified": [2026, 1, 1, 0, 0, 0, 0],
                }
            ],
        },
        {
            "userId": "903",
            "login": "sim_inactive",
            "firstName": "Former",
            "lastName": "Coordinator",
            "email": "inactive@example.com",
            "userActiveInStudy": False,
            "roles": [],
        },
    ]

    codings: list[dict[str, Any]] = [
        {
            "codingId": 1101,
            "studyKey": "STUDY",
            "siteId": 101,
            "siteName": "SITE",
            "subjectId": 201,
            "subjectKey": "SUB1",
            "formId": 301,
            "formName": "Demographics",
            "formKey": "F_DM",
            "recordId": 601,
            "variable": "V_GENDER",
            "value": "Female",
            "code": "C16576",
            "codedBy": "sim_user",
            "dictionaryName": "MedDRA",
            "dictionaryVersion": "26.1",
            "dateCoded": "2026-01-11T10:00:00Z",
            "reason": "Initial coding",
            "revision": 1,
            "lastUpdated": "2026-01-11T10:00:00Z",
        },
        {
            "codingId": 1102,
            "studyKey": "STUDY",
            "siteId": 101,
            "siteName": "SITE",
            "subjectId": 201,
            "subjectKey": "SUB1",
            "formId": 302,
            "formName": "Vital Signs",
            "formKey": "F_VS",
            "recordId": 602,
            "variable": "V_WEIGHT",
            "value": "68.5",
            "code": "W001",
            "codedBy": "sim_admin",
            "dictionaryName": "WHODrug",
            "dictionaryVersion": "2026-03",
            "dateCoded": "2026-01-11T10:05:00Z",
            "reason": "Automated coding",
            "revision": 1,
            "lastUpdated": "2026-01-11T10:05:00Z",
        },
    ]

    record_revisions: list[dict[str, Any]] = [
        build_record_revision(
            revision_id=1201,
            record_entry=records[0],
            revision_number=1,
            user="sim_user",
            role="Investigator",
            reason="Initial entry",
        ),
        build_record_revision(
            revision_id=1202,
            record_entry=records[1],
            revision_number=1,
            user="sim_user",
            role="Investigator",
            reason="Initial entry",
        ),
        build_record_revision(
            revision_id=1203,
            record_entry=records[2],
            revision_number=1,
            user="sim_user",
            role="Investigator",
            reason="Initial entry",
        ),
    ]

    jobs: dict[str, dict[str, Any]] = {
        "BATCH": {
            "jobId": "JOB-BATCH",
            "batchId": "BATCH",
            "state": "COMPLETED",
            "progress": 100,
            "totalRecords": 1,
            "successfulRecords": 1,
            "failedRecords": 0,
            "_results": {"status": "Completed", "total": 1, "success": 1, "failed": 0},
            "dateCreated": "2026-01-01T00:00:00Z",
            "dateStarted": "2026-01-01T00:00:00Z",
            "dateFinished": "2026-01-01T00:00:00Z",
        },
        "JOB-1002": {
            "jobId": "JOB-1002",
            "batchId": "JOB-1002",
            "state": "RUNNING",
            "progress": 50,
            "totalRecords": 10,
            "successfulRecords": 5,
            "failedRecords": 0,
            "_results": {"status": "Running", "total": 10, "success": 5, "failed": 0},
            "dateCreated": "2026-01-02T00:00:00Z",
            "dateStarted": "2026-01-02T00:00:00Z",
            "dateFinished": None,
        },
    }

    return {
        "studies": studies,
        "sites": sites,
        "subjects": subjects,
        "forms": forms,
        "visits": visits,
        "records": records,
        "queries": queries,
        "intervals": intervals,
        "variables": variables,
        "users": users,
        "codings": codings,
        "record_revisions": record_revisions,
        "jobs": jobs,
    }
