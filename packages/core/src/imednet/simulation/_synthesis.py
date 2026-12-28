"""Study-coherent fixture synthesis mixin for offline simulation state."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

from imednet.simulation._fixtures import build_record_revision


class _SimulationSynthesisMixin:
    """Synthesize study-scoped clinical entities from canonical ``STUDY`` templates."""

    if TYPE_CHECKING:
        sites: list[dict[str, Any]]
        subjects: list[dict[str, Any]]
        visits: list[dict[str, Any]]
        records: list[dict[str, Any]]
        queries: list[dict[str, Any]]
        codings: list[dict[str, Any]]
        record_revisions: list[dict[str, Any]]

    @staticmethod
    def _select_templates(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Select canonical ``STUDY`` fixture templates, falling back to existing items."""
        seeded = [entry for entry in items if entry.get("studyKey") == "STUDY"]
        return seeded if seeded else items

    def _synthesize_sites_unlocked(self, study_key: str) -> list[dict[str, Any]]:
        """Return deep-copied sites for *study_key*, synthesizing a fallback unless cleared."""
        matched = [copy.deepcopy(s) for s in self.sites if s.get("studyKey") == study_key]
        if matched:
            return matched
        if not self.sites:
            return []
        return [
            {
                "siteId": 101,
                "siteName": "SITE",
                "studyKey": study_key,
                "siteEnrollmentStatus": "Active",
                "dateCreated": "2026-01-01T00:00:00Z",
                "dateModified": "2026-01-01T00:00:00Z",
                "lastUpdated": "2026-01-01T00:00:00Z",
            }
        ]

    def _synthesize_subjects_unlocked(self, study_key: str) -> list[dict[str, Any]]:
        """Return deep-copied subjects for *study_key* bound to the study's primary site."""
        matched = [copy.deepcopy(s) for s in self.subjects if s.get("studyKey") == study_key]
        if matched:
            return matched
        if not self.subjects:
            return []
        study_sites = self._synthesize_sites_unlocked(study_key)
        primary_site: dict[str, Any] = (
            study_sites[0] if study_sites else {"siteId": 101, "siteName": "SITE"}
        )
        return [
            {
                "subjectId": 201,
                "subjectKey": "SUB1",
                "studyKey": study_key,
                "siteId": int(primary_site.get("siteId", 101)),
                "siteName": str(primary_site.get("siteName") or "SITE"),
                "subjectStatus": "Enrolled",
                "deleted": False,
                "keywords": [],
                "dateCreated": "2026-01-05T08:00:00Z",
                "dateModified": "2026-01-05T08:00:00Z",
                "lastUpdated": "2026-01-05T08:00:00Z",
            }
        ]

    def _resolve_primary_site_and_subject_unlocked(
        self, study_key: str
    ) -> tuple[int, str, int, str] | None:
        """Return ``(site_id, site_name, subject_id, subject_key)`` for *study_key*, or None if cleared."""
        subjects = self._synthesize_subjects_unlocked(study_key)
        if not subjects:
            return None
        primary_subject = subjects[0]
        sites = self._synthesize_sites_unlocked(study_key)
        default_site = sites[0] if sites else {"siteId": 101, "siteName": "SITE"}
        site_id = int(primary_subject.get("siteId", default_site.get("siteId", 101)))
        site_name = str(primary_subject.get("siteName") or default_site.get("siteName") or "SITE")
        subject_id = int(primary_subject.get("subjectId", 201))
        subject_key = str(primary_subject.get("subjectKey") or "SUB1")
        return site_id, site_name, subject_id, subject_key

    def _synthesize_visits_unlocked(self, study_key: str) -> list[dict[str, Any]]:
        """Return visits for *study_key* bound to its primary subject unless cleared."""
        matched = [copy.deepcopy(v) for v in self.visits if v.get("studyKey") == study_key]
        if matched:
            return matched
        if not self.visits:
            return []
        ctx = self._resolve_primary_site_and_subject_unlocked(study_key)
        if ctx is None:
            return []
        _, _, subject_id, subject_key = ctx
        return [
            dict(
                copy.deepcopy(v),
                studyKey=study_key,
                subjectId=subject_id,
                subjectKey=subject_key,
            )
            for v in self._select_templates(self.visits)
        ]

    def _synthesize_records_unlocked(self, study_key: str) -> list[dict[str, Any]]:
        """Return records for *study_key* bound to its primary site and subject unless cleared."""
        matched = [copy.deepcopy(r) for r in self.records if r.get("studyKey") == study_key]
        if matched:
            return matched
        if not self.records:
            return []
        ctx = self._resolve_primary_site_and_subject_unlocked(study_key)
        if ctx is None:
            return []
        site_id, _, subject_id, subject_key = ctx
        return [
            dict(
                copy.deepcopy(r),
                studyKey=study_key,
                siteId=site_id,
                subjectId=subject_id,
                subjectKey=subject_key,
            )
            for r in self._select_templates(self.records)
        ]

    def _synthesize_record_revisions_unlocked(self, study_key: str) -> list[dict[str, Any]]:
        """Return record revisions for *study_key* bound to its synthesized records unless cleared."""
        matched = [
            copy.deepcopy(r) for r in self.record_revisions if r.get("studyKey") == study_key
        ]
        if matched:
            return matched
        if not self.record_revisions or not self.records:
            return []
        synth_records = self._synthesize_records_unlocked(study_key)
        if not synth_records:
            return []
        template_rev_ids: dict[Any, int] = {
            r.get("recordId"): int(r["recordRevisionId"])
            for r in self.record_revisions
            if r.get("studyKey") == "STUDY" and r.get("recordRevisionId") is not None
        }
        return [
            build_record_revision(
                revision_id=template_rev_ids.get(rec.get("recordId"), 1201 + idx),
                record_entry=rec,
                revision_number=1,
                user="sim_user",
                role="Investigator",
                reason="Initial entry",
            )
            for idx, rec in enumerate(synth_records)
        ]

    def _synthesize_codings_unlocked(self, study_key: str) -> list[dict[str, Any]]:
        """Return codings for *study_key* bound to its primary site and subject unless cleared."""
        matched = [copy.deepcopy(c) for c in self.codings if c.get("studyKey") == study_key]
        if matched:
            return matched
        if not self.codings:
            return []
        ctx = self._resolve_primary_site_and_subject_unlocked(study_key)
        if ctx is None:
            return []
        site_id, site_name, subject_id, subject_key = ctx
        return [
            dict(
                copy.deepcopy(c),
                studyKey=study_key,
                siteId=site_id,
                siteName=site_name,
                subjectId=subject_id,
                subjectKey=subject_key,
            )
            for c in self._select_templates(self.codings)
        ]

    def _synthesize_queries_unlocked(self, study_key: str) -> list[dict[str, Any]]:
        """Return queries for *study_key* bound to its primary subject unless cleared."""
        matched = [copy.deepcopy(q) for q in self.queries if q.get("studyKey") == study_key]
        if matched:
            return matched
        if not self.queries:
            return []
        ctx = self._resolve_primary_site_and_subject_unlocked(study_key)
        if ctx is None:
            return []
        _, _, subject_id, subject_key = ctx
        return [
            dict(
                copy.deepcopy(q),
                studyKey=study_key,
                subjectId=subject_id,
                subjectKey=subject_key,
            )
            for q in self._select_templates(self.queries)
        ]

    def _materialize_study_fixtures_unlocked(self, study_key: str) -> None:
        """Materialize synthesized subjects, records, and revisions prior to mutating *study_key*."""
        if self.subjects and not any(s.get("studyKey") == study_key for s in self.subjects):
            self.subjects.extend(self._synthesize_subjects_unlocked(study_key))
        if self.records and not any(r.get("studyKey") == study_key for r in self.records):
            synth_records = self._synthesize_records_unlocked(study_key)
            synth_revisions = (
                self._synthesize_record_revisions_unlocked(study_key)
                if self.record_revisions
                and not any(rev.get("studyKey") == study_key for rev in self.record_revisions)
                else []
            )
            self.records.extend(synth_records)
            self.record_revisions.extend(synth_revisions)
