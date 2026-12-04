"""Job status, per-study isolation, and polling lifecycle mixin for simulation state."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

from imednet.models.jobs import (
    ACTIVE_JOB_STATES,
    InvalidJobStateError,
    Job,
    JobState,
    JobStatus,
    normalize_job_state,
)
from imednet.simulation._fixtures import advance_iso_timestamp, strip_private_keys

if TYPE_CHECKING:
    import threading


class _SimulationJobsMixin:
    """Resolve simulated batch jobs, public ``resultUrl`` status, and polling transitions."""

    if TYPE_CHECKING:
        _lock: threading.Lock
        _job_poll_counts: dict[str, int]
        _study_job_poll_counts: dict[tuple[str, str], int]
        _study_jobs: dict[tuple[str, str], tuple[int, dict[str, Any]]]
        jobs: dict[str, dict[str, Any]]

    def _resolve_job_view_unlocked(
        self, study_key: str | None, batch_id: str, *, materialize_for_poll: bool = False
    ) -> tuple[dict[str, Any], str] | None:
        """Resolve a job dictionary for *study_key*, enforcing study isolation on tagged jobs."""
        raw_job = self.jobs.get(batch_id)
        if raw_job is None:
            return None
        owner_study = raw_job.get("_study_key")
        if owner_study is not None:
            if study_key is not None and owner_study != study_key:
                return None
            return raw_job, str(owner_study)

        scope = study_key if study_key is not None else ""
        cached = self._study_jobs.get((scope, batch_id))
        if cached is not None and cached[0] == id(raw_job):
            return cached[1], scope
        if not materialize_for_poll:
            return raw_job, scope
        isolated = copy.deepcopy(raw_job)
        self._study_jobs[(scope, batch_id)] = (id(raw_job), isolated)
        return isolated, scope

    @staticmethod
    def _format_public_job_status(
        job: dict[str, Any],
        *,
        study_key: str | None,
        batch_id: str,
    ) -> dict[str, Any]:
        """Build a public job status payload without inline ``results`` or private keys."""
        has_stored_results = "_results" in job or "results" in job
        effective_study = job.get("_study_key") or study_key
        public_job = strip_private_keys(copy.deepcopy(job))
        public_job.pop("results", None)
        if has_stored_results and "resultUrl" not in public_job:
            if effective_study:
                public_job["resultUrl"] = (
                    f"/api/v1/edc/studies/{effective_study}/jobs/{batch_id}/results"
                )
            else:
                public_job["resultUrl"] = f"/jobs/{batch_id}/results"
        return public_job

    def get_jobs(self, study_key: str | None = None) -> list[dict[str, Any]]:
        """Return list of visible jobs for *study_key* with private tracking keys and inline results stripped."""
        with self._lock:
            visible: list[dict[str, Any]] = []
            for batch_id in self.jobs:
                resolved = self._resolve_job_view_unlocked(study_key, batch_id)
                if resolved is not None:
                    visible.append(
                        self._format_public_job_status(
                            resolved[0], study_key=study_key, batch_id=batch_id
                        )
                    )
            return visible

    def get_job_results(self, study_key: str | None, batch_id: str) -> Any | None:
        """Return job results by batch ID without advancing poll count, or None if missing."""
        with self._lock:
            resolved = self._resolve_job_view_unlocked(study_key, batch_id)
            if resolved is None:
                return None
            job_dict = resolved[0]
            if "_results" in job_dict:
                return copy.deepcopy(job_dict["_results"])
            return copy.deepcopy(job_dict.get("results", []))

    def get_job(self, study_key: str | None, batch_id: str) -> dict[str, Any] | None:
        """Return job status by batch ID, governing per-study state transitions on polling."""
        with self._lock:
            raw_job = self.jobs.get(batch_id)
            if raw_job is None:
                return None
            owner_study = raw_job.get("_study_key")
            if owner_study is not None and study_key is not None and owner_study != study_key:
                return None

            legacy_polls = raw_job.pop("_poll_count", None)
            resolved = self._resolve_job_view_unlocked(
                study_key, batch_id, materialize_for_poll=True
            )
            if resolved is None:
                return None
            job, scope = resolved
            job.pop("_poll_count", None)
            poll_key = (scope, batch_id)
            if poll_key not in self._study_job_poll_counts and isinstance(legacy_polls, int):
                self._study_job_poll_counts[poll_key] = legacy_polls
                if owner_study is not None or scope in ("", "STUDY"):
                    self._job_poll_counts[batch_id] = legacy_polls
                else:
                    self._job_poll_counts[f"{scope}:{batch_id}"] = legacy_polls

            raw_state = job.get("state")
            current_state: JobState | None = None
            if isinstance(raw_state, (str, JobState)) and str(raw_state).strip():
                try:
                    current_state = normalize_job_state(raw_state)
                except InvalidJobStateError:
                    current_state = None

            if current_state in ACTIVE_JOB_STATES:
                poll_count = self._study_job_poll_counts.get(poll_key, 0) + 1
                self._study_job_poll_counts[poll_key] = poll_count
                if owner_study is not None or scope in ("", "STUDY"):
                    self._job_poll_counts[batch_id] = poll_count
                else:
                    self._job_poll_counts[f"{scope}:{batch_id}"] = poll_count
                job["state"] = str(current_state)

                if current_state in {JobState.RUNNING, JobState.PROCESSING} and not job.get(
                    "dateStarted"
                ):
                    job["dateStarted"] = str(job.get("dateCreated") or "2026-01-02T00:00:00Z")

                if poll_count >= 2:
                    transitioned = Job.model_validate({"state": current_state}).transition_to(
                        JobState.COMPLETED
                    )
                    assert transitioned.state is not None
                    job["state"] = str(transitioned.state)
                    job["progress"] = 100

                    created_ts = str(job.get("dateCreated") or "2026-01-02T00:00:00Z")
                    job["dateCreated"] = created_ts
                    started_ts = str(job.get("dateStarted") or created_ts)
                    job["dateStarted"] = started_ts
                    if not job.get("dateFinished"):
                        job["dateFinished"] = advance_iso_timestamp(started_ts, seconds=5)

                    raw_results = job.get("_results") if "_results" in job else job.get("results")
                    if isinstance(raw_results, list):
                        total_rec = len(raw_results)
                        failed_rec = sum(
                            1
                            for entry in raw_results
                            if isinstance(entry, dict) and JobStatus._item_has_error(entry)
                        )
                        success_rec = max(0, total_rec - failed_rec)
                        if "totalRecords" in job or job.get("totalRecords") is not None:
                            job["totalRecords"] = total_rec
                        if "successfulRecords" in job or job.get("successfulRecords") is not None:
                            job["successfulRecords"] = success_rec
                        if "failedRecords" in job or job.get("failedRecords") is not None:
                            job["failedRecords"] = failed_rec
                        job["_results"] = copy.deepcopy(raw_results)
                        job.pop("results", None)
                    else:
                        existing_dict = raw_results if isinstance(raw_results, dict) else {}
                        raw_total = job.get("totalRecords")
                        total_rec = (
                            int(raw_total)
                            if raw_total is not None
                            else int(existing_dict.get("total", 1))
                        )
                        raw_failed = job.get("failedRecords")
                        failed_rec = (
                            int(raw_failed)
                            if raw_failed is not None
                            else int(existing_dict.get("failed", 0))
                        )
                        success_rec = max(0, total_rec - failed_rec)
                        job["totalRecords"] = total_rec
                        job["successfulRecords"] = success_rec
                        job["failedRecords"] = failed_rec
                        updated_results = dict(existing_dict)
                        updated_results.update(
                            {
                                "status": "Completed",
                                "total": total_rec,
                                "success": success_rec,
                                "failed": failed_rec,
                            }
                        )
                        job["_results"] = updated_results
                        job.pop("results", None)

            return self._format_public_job_status(job, study_key=study_key, batch_id=batch_id)
