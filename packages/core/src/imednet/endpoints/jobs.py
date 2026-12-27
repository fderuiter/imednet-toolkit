"""Endpoint for checking job status in a study."""

from typing import TYPE_CHECKING, Any, overload
from urllib.parse import urlsplit

import httpx

from imednet.config import ResultResolutionPolicy, should_resolve_results
from imednet.core.context import (
    _UNSET_ARG,
    require_bound_argument,
    resolve_study_key,
    sdk_governance_context,
)
from imednet.core.endpoint.dispatch import execute_operation
from imednet.core.endpoint.edc_mixin import EdcAsyncGetEndpoint, EdcSyncGetEndpoint
from imednet.core.endpoint.operations.get import PathGetOperation
from imednet.core.http_client_base import (
    _MAX_EXTERNAL_REDIRECTS,
    ExternalUrlError,
    _url_origin,
)
from imednet.models.jobs import JobStatus
from imednet.utils.job_poller import JobPollSummary, JobProgressHandler
from imednet.utils.typing import ItemId
from imednet.utils.url import validate_path_segment


def _is_same_origin_result_url(client: Any, url: str) -> bool:
    """Return True when *url* is a relative EDC path or matches the configured base_url origin."""
    if not isinstance(url, str):
        return False
    stripped = url.strip()
    if not stripped or any(ord(ch) <= 32 or ord(ch) == 127 for ch in stripped):
        return False
    if stripped.startswith("/") and not stripped.startswith("//"):
        return True
    try:
        parts = urlsplit(stripped)
    except ValueError:
        return False
    if (
        parts.scheme.lower() not in {"http", "https"}
        or parts.username is not None
        or parts.password is not None
        or not parts.hostname
        or "%" in parts.netloc
    ):
        return False
    base_url = getattr(client, "_base_url", None) or getattr(client, "base_url", None)
    if not isinstance(base_url, (httpx.URL, str)) or not str(base_url).strip():
        return False
    try:
        return _url_origin(stripped) == _url_origin(base_url)
    except Exception:
        return False


def _resolve_result_redirect_target(
    client: Any, current_url: str, response: Any, hop: int
) -> str | None:
    """Extract and resolve a 3xx redirect Location header from a same-origin resultUrl response."""
    status_code = getattr(response, "status_code", None)
    if not isinstance(status_code, int) or not (300 <= status_code < 400) or status_code == 304:
        return None
    if hop >= _MAX_EXTERNAL_REDIRECTS:
        raise ExternalUrlError("Maximum redirects exceeded for resultUrl")
    headers = getattr(response, "headers", None)
    get_header = getattr(headers, "get", None)
    location = get_header("Location") if callable(get_header) else None
    if not isinstance(location, str) or not location.strip():
        raise ExternalUrlError(f"Redirect response {status_code} missing Location header")
    base_url = getattr(client, "_base_url", None) or getattr(client, "base_url", None)
    try:
        if current_url.startswith("/") and isinstance(base_url, (httpx.URL, str)):
            anchor = httpx.URL(base_url).join(current_url)
        else:
            anchor = httpx.URL(current_url)
        return str(anchor.join(location.strip()))
    except httpx.InvalidURL as exc:
        raise ExternalUrlError(f"Malformed redirect Location header: {location!r}") from exc


class JobsOperationDef:
    """Definition for Job operations."""

    PATH = "jobs"
    MODEL = JobStatus

    @execute_operation
    def get(
        self,
        study_key: str | None = None,
        item_id: ItemId = _UNSET_ARG,
    ) -> PathGetOperation[JobStatus]:
        """Get a single Job by ID."""
        bound_item_id = require_bound_argument(item_id, name="item_id", method="get")
        self._require_item_id(bound_item_id)  # type: ignore
        resolved_study_key = resolve_study_key(
            study_key,
            requires_study_key=True,
            default_study_key=getattr(self, "_default_study_key", None),
            profile=getattr(self, "_profile", None),
        )
        self._validate_study_key(resolved_study_key)  # type: ignore
        validate_path_segment(bound_item_id, name="batch_id")
        path = self._get_endpoint_path(resolved_study_key, bound_item_id)  # type: ignore
        return PathGetOperation[JobStatus](
            path=path,
            parse_func=self._parse_item,  # type: ignore
            not_found_func=lambda: self._raise_not_found(resolved_study_key, bound_item_id),  # type: ignore
        )

    def _resolve_results_policy(self) -> ResultResolutionPolicy:
        """Return the active ResultResolutionPolicy inherited from the endpoint or client."""
        policy = getattr(self, "_result_resolution_policy", None)
        if isinstance(policy, ResultResolutionPolicy):
            return policy
        for client_attr in ("_client", "_async_client"):
            client = getattr(self, client_attr, None)
            if client is None:
                continue
            client_policy = getattr(client, "result_resolution_policy", None)
            if isinstance(client_policy, ResultResolutionPolicy):
                return client_policy
            cfg = getattr(client, "config", None)
            cfg_policy = getattr(cfg, "result_resolution_policy", None)
            if isinstance(cfg_policy, ResultResolutionPolicy):
                return cfg_policy
        return ResultResolutionPolicy.IF_RESULT_URL

    def _resolve_results_flag(self, resolve_results: bool | None) -> bool:
        """Resolve effective resultUrl fetching flag from explicit override or active policy."""
        return should_resolve_results(self._resolve_results_policy(), resolve_results)


class JobsEndpoint(JobsOperationDef, EdcSyncGetEndpoint[JobStatus]):  # type: ignore[misc]
    """Synchronous endpoint for managing Jobs."""

    if TYPE_CHECKING:

        @overload  # type: ignore[override]
        def get(self, study_key: str | None, item_id: ItemId) -> JobStatus: ...

        @overload
        def get(self, *, item_id: ItemId) -> JobStatus: ...

        def get(
            self,
            study_key: str | None = None,
            item_id: ItemId = ...,
        ) -> JobStatus:
            """Retrieve job status by batch ID."""
            ...

    def _fetch_result_url(self, url: str) -> Any:
        """Fetch a job resultUrl via same-origin client.get or hardened external HTTPS helper."""
        client = self._require_sync_client()
        current_url = url
        for hop in range(_MAX_EXTERNAL_REDIRECTS + 1):
            if _is_same_origin_result_url(client, current_url):
                target = current_url.strip()
                try:
                    response = client.get(target)
                except httpx.InvalidURL as exc:
                    raise ExternalUrlError(f"Malformed resultUrl: {current_url!r}") from exc
                next_url = _resolve_result_redirect_target(client, target, response, hop)
                if next_url is None:
                    return response
                current_url = next_url
                continue
            fetch_external = getattr(client, "fetch_external_url", None)
            if callable(fetch_external):
                return fetch_external(current_url)
            try:
                return client.get(current_url)
            except httpx.InvalidURL as exc:
                raise ExternalUrlError(f"Malformed resultUrl: {current_url!r}") from exc
        raise ExternalUrlError("Maximum redirects exceeded for resultUrl")

    def fetch_result(self, result_url: str) -> Any:
        """Fetch a terminal Job ``resultUrl`` payload via the hardened endpoint helper."""
        return self._fetch_result_url(result_url)

    @overload
    def poll(
        self,
        study_key: str | None,
        batch_id: str,
        *,
        interval: float = 5.0,
        timeout: float = 300.0,
        on_progress: JobProgressHandler | None = None,
        resolve_results: bool | None = None,
    ) -> JobStatus: ...

    @overload
    def poll(
        self,
        *,
        batch_id: str,
        interval: float = 5.0,
        timeout: float = 300.0,
        on_progress: JobProgressHandler | None = None,
        resolve_results: bool | None = None,
    ) -> JobStatus: ...

    def poll(
        self,
        study_key: str | None = None,
        batch_id: str = _UNSET_ARG,
        *,
        interval: float = 5.0,
        timeout: float = 300.0,
        on_progress: JobProgressHandler | None = None,
        resolve_results: bool | None = None,
    ) -> JobStatus:
        """Wait for a terminal Job, inspecting its ``resultUrl`` per policy or explicit override."""
        from imednet.utils.job_poller import JobPoller

        bound_batch_id = require_bound_argument(batch_id, name="batch_id", method="poll")
        resolved_study_key = resolve_study_key(
            study_key,
            requires_study_key=True,
            default_study_key=getattr(self, "_default_study_key", None),
            profile=getattr(self, "_profile", None),
        )
        self._validate_study_key(resolved_study_key)
        validate_path_segment(bound_batch_id, name="batch_id")
        should_resolve = self._resolve_results_flag(resolve_results)
        poller = JobPoller(self.get, fetch_result=self.fetch_result if should_resolve else None)
        with sdk_governance_context(self):
            if on_progress is None:
                return poller.run(resolved_study_key, bound_batch_id, interval, timeout)
            return poller.run(
                resolved_study_key, bound_batch_id, interval, timeout, on_progress=on_progress
            )

    @overload
    def poll_many(
        self,
        study_key: str | None,
        batch_ids: list[str],
        *,
        interval: float = 5.0,
        timeout: float = 300.0,
        on_progress: JobProgressHandler | None = None,
        fail_fast: bool = False,
        resolve_results: bool | None = None,
    ) -> JobPollSummary: ...

    @overload
    def poll_many(
        self,
        *,
        batch_ids: list[str],
        interval: float = 5.0,
        timeout: float = 300.0,
        on_progress: JobProgressHandler | None = None,
        fail_fast: bool = False,
        resolve_results: bool | None = None,
    ) -> JobPollSummary: ...

    def poll_many(
        self,
        study_key: str | None = None,
        batch_ids: list[str] = _UNSET_ARG,
        *,
        interval: float = 5.0,
        timeout: float = 300.0,
        on_progress: JobProgressHandler | None = None,
        fail_fast: bool = False,
        resolve_results: bool | None = None,
    ) -> JobPollSummary:
        """Collect terminal statuses and per-job failures, resolving ``resultUrl`` per policy or override."""
        from imednet.utils.job_poller import JobPoller

        bound_batch_ids = require_bound_argument(batch_ids, name="batch_ids", method="poll_many")
        resolved_study_key = resolve_study_key(
            study_key,
            requires_study_key=True,
            default_study_key=getattr(self, "_default_study_key", None),
            profile=getattr(self, "_profile", None),
        )
        self._validate_study_key(resolved_study_key)
        for batch_id in bound_batch_ids:
            validate_path_segment(batch_id, name="batch_id")
        should_resolve = self._resolve_results_flag(resolve_results)
        with sdk_governance_context(self):
            return JobPoller(
                self.get,
                fetch_result=self.fetch_result if should_resolve else None,
            ).poll_many(
                resolved_study_key,
                bound_batch_ids,
                interval,
                timeout,
                on_progress=on_progress,
                fail_fast=fail_fast,
            )


class AsyncJobsEndpoint(JobsOperationDef, EdcAsyncGetEndpoint[JobStatus]):  # type: ignore[misc]
    """Asynchronous endpoint for managing Jobs."""

    if TYPE_CHECKING:

        @overload  # type: ignore[override]
        async def get(self, study_key: str | None, item_id: ItemId) -> JobStatus: ...

        @overload
        async def get(self, *, item_id: ItemId) -> JobStatus: ...

        async def get(
            self,
            study_key: str | None = None,
            item_id: ItemId = ...,
        ) -> JobStatus:
            """Asynchronously retrieve job status by batch ID."""
            ...

    async def _fetch_result_url(self, url: str) -> Any:
        """Asynchronously fetch a job resultUrl via same-origin client.get or external HTTPS helper."""
        client = self._require_async_client()
        current_url = url
        for hop in range(_MAX_EXTERNAL_REDIRECTS + 1):
            if _is_same_origin_result_url(client, current_url):
                target = current_url.strip()
                try:
                    response = await client.get(target)
                except httpx.InvalidURL as exc:
                    raise ExternalUrlError(f"Malformed resultUrl: {current_url!r}") from exc
                next_url = _resolve_result_redirect_target(client, target, response, hop)
                if next_url is None:
                    return response
                current_url = next_url
                continue
            fetch_external = getattr(client, "fetch_external_url", None)
            if callable(fetch_external):
                return await fetch_external(current_url)
            try:
                return await client.get(current_url)
            except httpx.InvalidURL as exc:
                raise ExternalUrlError(f"Malformed resultUrl: {current_url!r}") from exc
        raise ExternalUrlError("Maximum redirects exceeded for resultUrl")

    async def fetch_result(self, result_url: str) -> Any:
        """Asynchronously fetch a terminal Job ``resultUrl`` payload via the hardened helper."""
        return await self._fetch_result_url(result_url)

    @overload
    async def poll(
        self,
        study_key: str | None,
        batch_id: str,
        *,
        interval: float = 5.0,
        timeout: float = 300.0,
        on_progress: JobProgressHandler | None = None,
        resolve_results: bool | None = None,
    ) -> JobStatus: ...

    @overload
    async def poll(
        self,
        *,
        batch_id: str,
        interval: float = 5.0,
        timeout: float = 300.0,
        on_progress: JobProgressHandler | None = None,
        resolve_results: bool | None = None,
    ) -> JobStatus: ...

    async def poll(
        self,
        study_key: str | None = None,
        batch_id: str = _UNSET_ARG,
        *,
        interval: float = 5.0,
        timeout: float = 300.0,
        on_progress: JobProgressHandler | None = None,
        resolve_results: bool | None = None,
    ) -> JobStatus:
        """Wait asynchronously for a terminal Job, inspecting ``resultUrl`` per policy or override."""
        from imednet.utils.job_poller import AsyncJobPoller

        bound_batch_id = require_bound_argument(batch_id, name="batch_id", method="poll")
        resolved_study_key = resolve_study_key(
            study_key,
            requires_study_key=True,
            default_study_key=getattr(self, "_default_study_key", None),
            profile=getattr(self, "_profile", None),
        )
        self._validate_study_key(resolved_study_key)
        validate_path_segment(bound_batch_id, name="batch_id")
        should_resolve = self._resolve_results_flag(resolve_results)
        poller = AsyncJobPoller(
            self.get,
            fetch_result=self.fetch_result if should_resolve else None,
        )
        with sdk_governance_context(self):
            if on_progress is None:
                return await poller.run(resolved_study_key, bound_batch_id, interval, timeout)
            return await poller.run(
                resolved_study_key, bound_batch_id, interval, timeout, on_progress=on_progress
            )

    @overload
    async def poll_many(
        self,
        study_key: str | None,
        batch_ids: list[str],
        *,
        interval: float = 5.0,
        timeout: float = 300.0,
        on_progress: JobProgressHandler | None = None,
        fail_fast: bool = False,
        resolve_results: bool | None = None,
    ) -> JobPollSummary: ...

    @overload
    async def poll_many(
        self,
        *,
        batch_ids: list[str],
        interval: float = 5.0,
        timeout: float = 300.0,
        on_progress: JobProgressHandler | None = None,
        fail_fast: bool = False,
        resolve_results: bool | None = None,
    ) -> JobPollSummary: ...

    async def poll_many(
        self,
        study_key: str | None = None,
        batch_ids: list[str] = _UNSET_ARG,
        *,
        interval: float = 5.0,
        timeout: float = 300.0,
        on_progress: JobProgressHandler | None = None,
        fail_fast: bool = False,
        resolve_results: bool | None = None,
    ) -> JobPollSummary:
        """Collect async terminal statuses and failures, resolving ``resultUrl`` per policy or override."""
        from imednet.utils.job_poller import AsyncJobPoller

        bound_batch_ids = require_bound_argument(batch_ids, name="batch_ids", method="poll_many")
        resolved_study_key = resolve_study_key(
            study_key,
            requires_study_key=True,
            default_study_key=getattr(self, "_default_study_key", None),
            profile=getattr(self, "_profile", None),
        )
        self._validate_study_key(resolved_study_key)
        for batch_id in bound_batch_ids:
            validate_path_segment(batch_id, name="batch_id")
        should_resolve = self._resolve_results_flag(resolve_results)
        with sdk_governance_context(self):
            return await AsyncJobPoller(
                self.get,
                fetch_result=self.fetch_result if should_resolve else None,
            ).async_poll_many(
                resolved_study_key,
                bound_batch_ids,
                interval,
                timeout,
                on_progress=on_progress,
                fail_fast=fail_fast,
            )
