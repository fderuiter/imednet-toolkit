"""Record creation, subject enrollment, and revision audit mixin for simulation state."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

from imednet.models.record_revisions import RecordRevision
from imednet.models.records import Record, normalize_record_status
from imednet.simulation._fixtures import RECORD_ENVELOPE_KEYS, build_record_revision

if TYPE_CHECKING:
    import threading


class _SimulationRecordsMixin:
    """Mutate simulated records, enroll subjects, and append monotonic audit revisions."""

    if TYPE_CHECKING:
        _lock: threading.Lock
        _next_subject_id: int
        _next_record_id: int
        _next_revision_id: int
        _next_batch_num: int
        sites: list[dict[str, Any]]
        subjects: list[dict[str, Any]]
        forms: list[dict[str, Any]]
        visits: list[dict[str, Any]]
        records: list[dict[str, Any]]
        intervals: list[dict[str, Any]]
        variables: list[dict[str, Any]]
        record_revisions: list[dict[str, Any]]
        jobs: dict[str, dict[str, Any]]

        def _materialize_study_fixtures_unlocked(self, study_key: str) -> None: ...

    @staticmethod
    def _build_record_revision(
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
        return build_record_revision(
            revision_id=revision_id,
            record_entry=record_entry,
            revision_number=revision_number,
            data_revision=data_revision,
            user=user,
            role=role,
            reason=reason,
            record_oid=record_oid,
            subject_oid=subject_oid,
            date_created=date_created,
        )

    def _resolve_form_identifiers(self, study_key: str, item: dict[str, Any]) -> tuple[int, str]:
        """Resolve ``(formId, formKey)`` from study forms with deterministic fallbacks."""
        raw_form_key = str(item.get("formKey") or "").strip()
        raw_form_id = item.get("formId")
        study_forms = [f for f in self.forms if f.get("studyKey") == study_key]
        candidates = study_forms + [f for f in self.forms if f.get("studyKey") != study_key]

        if raw_form_key and raw_form_id is not None:
            return int(raw_form_id), raw_form_key
        if raw_form_key:
            matched = next((f for f in candidates if f.get("formKey") == raw_form_key), None)
            resolved_id = (
                int(matched["formId"])
                if matched is not None and matched.get("formId") is not None
                else 301
            )
            return resolved_id, raw_form_key
        if raw_form_id is not None:
            target_id = int(raw_form_id)
            matched = next((f for f in candidates if f.get("formId") == target_id), None)
            resolved_key = (
                str(matched["formKey"])
                if matched is not None and matched.get("formKey")
                else "F_DM"
            )
            return target_id, resolved_key
        if study_forms:
            first = study_forms[0]
            return int(first.get("formId", 301)), str(first.get("formKey", "F_DM"))
        return 301, "F_DM"

    def _resolve_site_identifiers(
        self,
        study_key: str,
        item: dict[str, Any],
        existing_subject: dict[str, Any] | None,
    ) -> tuple[int, str]:
        """Resolve ``(siteId, siteName)`` from ``self.sites`` or enrolled subject."""
        study_sites = [s for s in self.sites if s.get("studyKey") == study_key]
        other_sites = [s for s in self.sites if s.get("studyKey") != study_key]
        all_sites = study_sites + other_sites
        default_site: dict[str, Any] = (
            study_sites[0] if study_sites else {"siteId": 101, "siteName": "SITE"}
        )

        requested_name = str(item.get("siteName") or "").strip()
        requested_id = item.get("siteId")

        if requested_name:
            matched = next((s for s in all_sites if s.get("siteName") == requested_name), None)
            site_id = (
                int(requested_id)
                if requested_id is not None
                else int(matched["siteId"])
                if matched is not None and matched.get("siteId") is not None
                else int(default_site["siteId"])
            )
            return site_id, requested_name

        if requested_id is not None:
            target_id = int(requested_id)
            matched = next((s for s in all_sites if s.get("siteId") == target_id), None)
            site_name = (
                str(matched["siteName"])
                if matched is not None and matched.get("siteName")
                else str(default_site["siteName"])
            )
            return target_id, site_name

        if existing_subject is not None:
            subj_site_id = int(existing_subject.get("siteId", default_site["siteId"]))
            subj_site_name = str(existing_subject.get("siteName") or "")
            if not subj_site_name:
                matched = next((s for s in all_sites if s.get("siteId") == subj_site_id), None)
                subj_site_name = (
                    str(matched["siteName"])
                    if matched is not None and matched.get("siteName")
                    else str(default_site["siteName"])
                )
            return subj_site_id, subj_site_name

        return int(default_site["siteId"]), str(default_site["siteName"])

    def _resolve_interval_and_visit(
        self,
        study_key: str,
        subj_key: str,
        item: dict[str, Any],
    ) -> tuple[int | None, int | None]:
        """Resolve ``(intervalId, visitId)`` from ``self.intervals`` and ``self.visits``."""
        raw_interval_id = item.get("intervalId")
        raw_interval_name = str(item.get("intervalName") or "").strip()
        raw_visit_id = item.get("visitId")

        resolved_interval_id: int | None = None
        if raw_interval_id is not None:
            resolved_interval_id = int(raw_interval_id)
        elif raw_interval_name:
            sources = [
                *[i for i in self.intervals if i.get("studyKey") == study_key],
                *[v for v in self.visits if v.get("studyKey") == study_key],
                *[i for i in self.intervals if i.get("studyKey") != study_key],
                *[v for v in self.visits if v.get("studyKey") != study_key],
            ]
            matched_interval = next(
                (
                    entry
                    for entry in sources
                    if entry.get("intervalName") == raw_interval_name
                    and entry.get("intervalId") is not None
                ),
                None,
            )
            if matched_interval is None:
                lowered = raw_interval_name.lower()
                matched_interval = next(
                    (
                        entry
                        for entry in sources
                        if str(entry.get("intervalName") or "").strip().lower() == lowered
                        and entry.get("intervalId") is not None
                    ),
                    None,
                )
            if matched_interval is not None:
                resolved_interval_id = int(matched_interval["intervalId"])

        if raw_visit_id is not None:
            return resolved_interval_id, int(raw_visit_id)

        if resolved_interval_id is None:
            return None, None

        visit_candidates = [
            *[
                v
                for v in self.visits
                if v.get("studyKey") == study_key
                and v.get("subjectKey") == subj_key
                and v.get("intervalId") == resolved_interval_id
            ],
            *[
                v
                for v in self.visits
                if v.get("studyKey") == study_key and v.get("intervalId") == resolved_interval_id
            ],
            *[v for v in self.visits if v.get("intervalId") == resolved_interval_id],
        ]
        matched_visit = next(
            (v for v in visit_candidates if v.get("visitId") is not None),
            None,
        )
        resolved_visit_id = int(matched_visit["visitId"]) if matched_visit is not None else None
        return resolved_interval_id, resolved_visit_id

    @staticmethod
    def _extract_record_data(item: dict[str, Any]) -> dict[str, Any]:
        """Extract record variable dictionary from a request payload."""
        for key in ("data", "recordData"):
            if key in item:
                candidate = item[key]
                if hasattr(candidate, "model_dump"):
                    dumped = candidate.model_dump()
                    if isinstance(dumped, dict):
                        return copy.deepcopy(dumped)
                if isinstance(candidate, dict):
                    return copy.deepcopy(candidate)
        return {k: copy.deepcopy(v) for k, v in item.items() if k not in RECORD_ENVELOPE_KEYS}

    def _append_validated_revision(
        self,
        *,
        study_key: str,
        record_entry: dict[str, Any],
        data_changed: bool,
        user: str,
        role: str,
        reason: str,
        record_oid: str | None,
        subject_oid: str | None,
        date_created: str,
    ) -> None:
        """Append a monotonic ``RecordRevision`` entry for *record_entry*."""
        rec_id = int(record_entry["recordId"])
        prev_revisions = [
            r
            for r in self.record_revisions
            if r.get("studyKey") == study_key and r.get("recordId") == rec_id
        ]
        prev_rec_rev = max((int(r.get("recordRevision") or 0) for r in prev_revisions), default=0)
        prev_data_rev = max((int(r.get("dataRevision") or 0) for r in prev_revisions), default=0)
        rev_num = prev_rec_rev + 1
        data_rev = (prev_data_rev + 1) if (data_changed or prev_data_rev == 0) else prev_data_rev

        self._next_revision_id += 1
        new_revision = self._build_record_revision(
            revision_id=self._next_revision_id,
            record_entry=record_entry,
            revision_number=rev_num,
            data_revision=data_rev,
            user=user,
            role=role,
            reason=reason,
            record_oid=record_oid,
            subject_oid=subject_oid,
            date_created=date_created,
        )
        validated_curr = RecordRevision.model_validate(new_revision)
        if prev_revisions:
            validated_prev = RecordRevision.model_validate(prev_revisions[-1])
            validated_curr.validate_follows(validated_prev)
        self.record_revisions.append(new_revision)

    def create_records(
        self, study_key: str, records_data: list[dict[str, Any] | Any]
    ) -> dict[str, Any]:
        """Store or update records in memory, enroll subjects, append revisions, and return a Job."""
        from imednet.core.context import get_simulated_record_keywords_context

        sim_kw_by_idx = get_simulated_record_keywords_context()
        with self._lock:
            self._materialize_study_fixtures_unlocked(study_key)
            job_results: list[dict[str, Any]] = []

            for idx, raw_item in enumerate(records_data):
                item: dict[str, Any] = (
                    raw_item.model_dump(by_alias=True)
                    if hasattr(raw_item, "model_dump")
                    else dict(raw_item)
                )
                rec_data = self._extract_record_data(item)
                has_explicit_form = any(
                    item.get(k) is not None and str(item.get(k)).strip() != ""
                    for k in ("formKey", "formId")
                )
                is_registration_item = any(
                    item.get(k) is not None and str(item.get(k)).strip() != ""
                    for k in ("siteName", "siteId")
                )
                form_id, form_key = self._resolve_form_identifiers(study_key, item)
                raw_subj_key = str(item.get("subjectKey") or "").strip()
                raw_subj_id = item.get("subjectId")
                raw_subject_oid = item.get("subjectOid")
                subject_oid = (
                    str(raw_subject_oid).strip()
                    if raw_subject_oid is not None and str(raw_subject_oid).strip()
                    else None
                )
                if not raw_subj_key and (raw_subj_id is not None or subject_oid is not None):
                    matched_by_id_or_oid = next(
                        (
                            s
                            for s in self.subjects
                            if s.get("studyKey") == study_key
                            and (
                                (raw_subj_id is not None and s.get("subjectId") == int(raw_subj_id))
                                or (subject_oid is not None and s.get("subjectOid") == subject_oid)
                            )
                        ),
                        None,
                    )
                    if matched_by_id_or_oid is not None and not is_registration_item:
                        raw_subj_key = str(matched_by_id_or_oid.get("subjectKey") or "").strip()
                requested_rec_id = item.get("recordId")
                raw_record_oid = item.get("recordOid")
                record_oid = (
                    str(raw_record_oid).strip()
                    if raw_record_oid is not None and str(raw_record_oid).strip()
                    else None
                )
                raw_visit_id = item.get("visitId")
                resolved_interval_id, resolved_visit_id = self._resolve_interval_and_visit(
                    study_key, raw_subj_key, item
                )

                def _select_candidate_record(
                    candidates: list[dict[str, Any]],
                    current_data: dict[str, Any],
                ) -> dict[str, Any] | None:
                    if not candidates:
                        return None
                    if len(candidates) == 1 or not current_data:
                        return candidates[0]
                    data_keys = set(current_data)
                    var_pool = [
                        v for v in self.variables if v.get("studyKey") == study_key
                    ] or self.variables
                    for cand in candidates:
                        cand_data = cand.get("recordData") or {}
                        if data_keys & set(cand_data):
                            return cand
                        cand_fk = cand.get("formKey")
                        cand_fid = cand.get("formId")
                        cand_vars = {
                            str(v.get("variableName"))
                            for v in var_pool
                            if (cand_fk and v.get("formKey") == cand_fk)
                            or (cand_fid is not None and v.get("formId") == cand_fid)
                        }
                        if data_keys & cand_vars:
                            return cand
                    return candidates[0]

                existing_record: dict[str, Any] | None = None
                if requested_rec_id is not None:
                    target_rec_id = int(requested_rec_id)
                    existing_record = next(
                        (
                            r
                            for r in self.records
                            if r.get("studyKey") == study_key and r.get("recordId") == target_rec_id
                        ),
                        None,
                    )
                elif record_oid is not None:
                    existing_record = next(
                        (
                            r
                            for r in self.records
                            if r.get("studyKey") == study_key
                            and (
                                r.get("recordOid") == record_oid
                                or f"REC-{r.get('recordId')}" == record_oid
                            )
                        ),
                        None,
                    )
                elif raw_visit_id is not None and resolved_visit_id is not None:
                    visit_candidates = [
                        r
                        for r in self.records
                        if r.get("studyKey") == study_key
                        and r.get("visitId") == resolved_visit_id
                        and not r.get("deleted", False)
                        and (not raw_subj_key or r.get("subjectKey") == raw_subj_key)
                        and (
                            not has_explicit_form
                            or r.get("formKey") == form_key
                            or r.get("formId") == form_id
                        )
                    ]
                    existing_record = _select_candidate_record(visit_candidates, rec_data)
                elif resolved_interval_id is not None and (
                    raw_subj_key or not is_registration_item
                ):
                    interval_candidates = [
                        r
                        for r in self.records
                        if r.get("studyKey") == study_key
                        and (not raw_subj_key or r.get("subjectKey") == raw_subj_key)
                        and (
                            not has_explicit_form
                            or r.get("formKey") == form_key
                            or r.get("formId") == form_id
                        )
                        and r.get("intervalId") == resolved_interval_id
                        and not r.get("deleted", False)
                    ]
                    if (
                        raw_subj_key
                        or len(interval_candidates) == 1
                        or (interval_candidates and rec_data)
                    ):
                        existing_record = _select_candidate_record(interval_candidates, rec_data)

                modified_ts = str(item.get("dateModified") or "2026-11-15T00:00:00Z")
                updated_ts = str(item.get("lastUpdated") or modified_ts)
                user_str = str(item.get("user") or "sim_user")
                role_str = str(item.get("role") or "Investigator")

                if existing_record is not None:
                    rec_id = int(existing_record["recordId"])
                    subj_id = int(existing_record.get("subjectId", 201))
                    subj_key = raw_subj_key or str(existing_record.get("subjectKey", "SUB1"))
                    if not has_explicit_form:
                        form_key = str(existing_record.get("formKey") or form_key)
                        if existing_record.get("formId") is not None:
                            form_id = int(existing_record["formId"])
                    prev_data = copy.deepcopy(existing_record.get("recordData") or {})
                    merged_data = copy.deepcopy(prev_data)
                    merged_data.update(rec_data)
                    status_changed = False

                    if "recordStatus" in item:
                        target_status = item["recordStatus"]
                        if target_status is not None:
                            old_status = existing_record.get("recordStatus")
                            old_deleted = bool(existing_record.get("deleted", False))
                            norm_old = normalize_record_status(old_status)
                            norm_new = normalize_record_status(target_status)
                            if old_deleted or norm_old != norm_new:
                                rec_model = Record.model_validate(
                                    {"recordStatus": old_status, "deleted": old_deleted}
                                )
                                transitioned = rec_model.transition_to(target_status)
                                existing_record["recordStatus"] = str(transitioned)
                                if rec_model.is_deleted:
                                    existing_record["deleted"] = True
                                status_changed = True
                            else:
                                existing_record["recordStatus"] = str(norm_new)

                    data_changed = merged_data != prev_data
                    existing_record["recordData"] = merged_data
                    existing_record["formKey"] = form_key
                    if existing_record.get("formId") is None or has_explicit_form:
                        existing_record["formId"] = form_id
                    if record_oid is not None:
                        existing_record["recordOid"] = record_oid
                    else:
                        existing_record.setdefault("recordOid", f"REC-{rec_id}")
                    matched_subj = next(
                        (
                            s
                            for s in self.subjects
                            if s.get("studyKey") == study_key and s.get("subjectKey") == subj_key
                        ),
                        None,
                    )
                    if matched_subj is not None:
                        matched_subj["dateModified"] = modified_ts
                        matched_subj["lastUpdated"] = updated_ts
                    existing_record.setdefault("studyKey", study_key)
                    existing_record.setdefault("subjectId", subj_id)
                    existing_record.setdefault("subjectKey", subj_key)
                    existing_record.setdefault(
                        "siteId",
                        self._resolve_site_identifiers(study_key, item, matched_subj)[0],
                    )
                    existing_record.setdefault("intervalId", resolved_interval_id)
                    existing_record.setdefault("recordStatus", "Record Incomplete")
                    existing_record.setdefault("dateCreated", modified_ts)
                    existing_record["dateModified"] = modified_ts
                    existing_record["lastUpdated"] = updated_ts

                    job_results.append(
                        {
                            "recordId": rec_id,
                            "subjectId": subj_id,
                            "subjectKey": subj_key,
                            "formKey": form_key,
                            "status": "SUCCESS",
                        }
                    )
                    self._append_validated_revision(
                        study_key=study_key,
                        record_entry=existing_record,
                        data_changed=data_changed or (not status_changed and bool(rec_data)),
                        user=user_str,
                        role=role_str,
                        reason=str(item.get("reasonForChange") or "Record updated"),
                        record_oid=record_oid,
                        subject_oid=subject_oid,
                        date_created=updated_ts,
                    )
                    continue

                self._next_record_id += 1
                rec_id = self._next_record_id
                subj_key = raw_subj_key or f"SUBJ-{rec_id}"

                existing_subject = next(
                    (
                        s
                        for s in self.subjects
                        if s.get("studyKey") == study_key and s.get("subjectKey") == subj_key
                    ),
                    None,
                )
                site_id, site_name = self._resolve_site_identifiers(
                    study_key, item, existing_subject
                )
                created_ts = str(item.get("dateCreated") or modified_ts)

                if existing_subject is not None:
                    subj_id = int(existing_subject.get("subjectId", 201))
                    existing_subject["dateModified"] = modified_ts
                    existing_subject["lastUpdated"] = updated_ts
                else:
                    if raw_subj_id is not None:
                        subj_id = int(raw_subj_id)
                        self._next_subject_id = max(self._next_subject_id, subj_id)
                    else:
                        max_subj_id = max(
                            (
                                int(s["subjectId"])
                                for s in self.subjects
                                if s.get("subjectId") is not None
                            ),
                            default=0,
                        )
                        self._next_subject_id = max(self._next_subject_id, max_subj_id) + 1
                        subj_id = self._next_subject_id
                    item_keywords = item.get("keywords")
                    if (
                        item_keywords is None
                        and sim_kw_by_idx is not None
                        and idx < len(sim_kw_by_idx)
                    ):
                        item_keywords = sim_kw_by_idx[idx]
                    new_subject: dict[str, Any] = {
                        "subjectId": subj_id,
                        "subjectKey": subj_key,
                        "studyKey": study_key,
                        "siteId": site_id,
                        "siteName": site_name,
                        "subjectStatus": str(item.get("subjectStatus") or "Enrolled"),
                        "deleted": False,
                        "keywords": copy.deepcopy(item_keywords or []),
                        "dateCreated": created_ts,
                        "dateModified": modified_ts,
                        "lastUpdated": updated_ts,
                    }
                    if subject_oid is not None:
                        new_subject["subjectOid"] = subject_oid
                    self.subjects.append(new_subject)

                if resolved_interval_id is not None and resolved_visit_id is None:
                    _, resolved_visit_id = self._resolve_interval_and_visit(
                        study_key, subj_key, {"intervalId": resolved_interval_id}
                    )

                raw_status = item.get("recordStatus")
                norm_status = normalize_record_status(
                    raw_status if raw_status is not None else "Complete"
                )
                record_status_str = str(norm_status) if norm_status is not None else "Complete"

                record_entry = {
                    "recordId": rec_id,
                    "recordOid": record_oid if record_oid is not None else f"REC-{rec_id}",
                    "studyKey": study_key,
                    "subjectKey": subj_key,
                    "subjectId": subj_id,
                    "formId": form_id,
                    "formKey": form_key,
                    "visitId": resolved_visit_id,
                    "intervalId": resolved_interval_id,
                    "siteId": site_id,
                    "recordType": str(item.get("recordType") or "Standard"),
                    "recordStatus": record_status_str,
                    "recordData": rec_data,
                    "deleted": record_status_str == "DELETED",
                    "dateCreated": created_ts,
                    "dateModified": modified_ts,
                    "lastUpdated": updated_ts,
                }
                self.records.append(record_entry)
                job_results.append(
                    {
                        "recordId": rec_id,
                        "subjectId": subj_id,
                        "subjectKey": subj_key,
                        "formKey": form_key,
                        "status": "SUCCESS",
                    }
                )
                self._append_validated_revision(
                    study_key=study_key,
                    record_entry=record_entry,
                    data_changed=True,
                    user=user_str,
                    role=role_str,
                    reason=str(item.get("reasonForChange") or "Record created"),
                    record_oid=record_oid,
                    subject_oid=subject_oid,
                    date_created=created_ts,
                )

            batch_id = f"BATCH-{self._next_batch_num}"
            job_id = f"JOB-{self._next_batch_num}"
            self._next_batch_num += 1

            job = {
                "jobId": job_id,
                "batchId": batch_id,
                "state": "COMPLETED",
                "progress": 100,
                "totalRecords": len(records_data),
                "successfulRecords": len(records_data),
                "failedRecords": 0,
                "resultUrl": f"/api/v1/edc/studies/{study_key}/jobs/{batch_id}/results",
                "_results": job_results,
                "dateCreated": "2026-11-15T00:00:00Z",
                "dateStarted": "2026-11-15T00:00:00Z",
                "dateFinished": "2026-11-15T00:00:00Z",
                "_study_key": study_key,
            }
            self.jobs[batch_id] = job
            return {
                "jobId": job_id,
                "batchId": batch_id,
                "state": "COMPLETED",
                "dateCreated": "2026-11-15T00:00:00Z",
                "dateStarted": "2026-11-15T00:00:00Z",
                "dateFinished": "2026-11-15T00:00:00Z",
            }
