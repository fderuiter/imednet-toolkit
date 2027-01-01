"""MultiStudyOrchestrator: concurrent multi-study pipeline engine.

This module provides the :class:`MultiStudyOrchestrator` class, which drives
parallel execution of a user-supplied pipeline function across all active
iMednet study boundaries discovered via the SDK's studies endpoint.

Three-step usage
----------------

1. **Construct** the orchestrator with a live SDK instance::

       orchestrator = MultiStudyOrchestrator(sdk, max_workers=8)

2. **Define** a pipeline callable that conforms to
   :class:`~imednet.orchestration.StudyWorkerCallable`::

       def my_pipeline(study_key, sdk, study_logger, **kwargs):
           study_logger.info("Running pipeline for %s", study_key)
           subjects = sdk.subjects.list(study_key=study_key)
           return {"count": len(list(subjects))}

3. **Execute** and inspect results::

       results = orchestrator.execute_pipeline(
           my_pipeline,
           whitelist={"PROT-01", "PROT-02"},
       )
       for study_key, r in results.items():
           print(study_key, r["status"], r["duration_seconds"])

Each study runs in its own :func:`~imednet.core.context.study_context`,
so context-sensitive SDK calls resolve the correct study automatically.
Per-study failures are captured in the result dict (``status="FAILED"``)
and never propagate as exceptions, ensuring fault isolation.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any
from unittest.mock import NonCallableMock

from imednet.core.context import (
    extract_sdk_base_url,
    extract_sdk_profile,
    get_base_url_context,
    get_profile_context,
    reset_base_url_context,
    set_base_url_context,
)
from imednet.core.context import profile_context as _profile_context
from imednet.core.context import sdk_governance_context as _sdk_governance_context
from imednet.core.context import study_context as _study_context
from imednet.errors.orchestration import FilterConflictError, OriginMismatchError
from imednet.orchestration.logging import StudyContextLogAdapter, make_study_logger
from imednet.orchestration.types import (
    AsyncStudyWorkerCallable,
    OrchestratorResult,
    StudyTarget,
    StudyWorkerCallable,
    T_Output,
)
from imednet.utils.async_bridge import (
    SyncToAsyncFacadeAdapter,
    call_async_facade_method,
    is_async_facade,
    maybe_to_thread,
    run_sync_over_async,
)
from imednet.utils.security import validate_profile_name
from imednet.utils.url import normalize_cache_origin

if TYPE_CHECKING:
    from imednet.spi.facade import AsyncImednetFacade, ImednetFacade

logger = logging.getLogger(__name__)
_DURATION_PRECISION = 4


class AdaptiveConcurrencyLimiter:
    """Manages adaptive backpressure by limiting concurrency based on task latency."""

    def __init__(self, initial_concurrency: int) -> None:
        """Initialize the adaptive concurrency limiter.

        Args:
            initial_concurrency: The starting maximum number of concurrent tasks.
        """
        self._max_concurrency = initial_concurrency
        self._current_concurrency = 0
        self._cond = threading.Condition()
        self._async_cond: asyncio.Condition | None = None
        self._async_loop: asyncio.AbstractEventLoop | None = None
        self._latency_baseline: float | None = None
        self._lock = threading.Lock()
        self._min_concurrency = 1
        self._initial_concurrency = initial_concurrency

    def _get_async_cond(self) -> asyncio.Condition:
        loop = asyncio.get_running_loop()
        if self._async_cond is None or self._async_loop is not loop:
            self._async_cond = asyncio.Condition()
            self._async_loop = loop
        return self._async_cond

    def acquire(self) -> None:
        """Acquire a concurrency slot synchronously, blocking if the limit is reached."""
        with self._cond:
            while self._current_concurrency >= self._max_concurrency:
                self._cond.wait()
            self._current_concurrency += 1

    def release(self) -> None:
        """Release a concurrency slot synchronously and notify waiting threads."""
        with self._cond:
            self._current_concurrency -= 1
            self._cond.notify_all()

    async def acquire_async(self) -> None:
        """Asynchronously acquire a concurrency slot on the active event loop."""
        cond = self._get_async_cond()
        async with cond:
            while self._current_concurrency >= self._max_concurrency:
                await cond.wait()
            self._current_concurrency += 1

    async def release_async(self) -> None:
        """Asynchronously release a concurrency slot and wake waiting tasks."""
        cond = self._get_async_cond()
        async with cond:
            self._current_concurrency -= 1
            cond.notify_all()

    def record_latency(self, latency: float) -> None:
        """Record the latency of a completed task and adjust concurrency.

        Args:
            latency: The time taken to complete the task in seconds.
        """
        increased = False
        with self._lock:
            if self._latency_baseline is None:
                self._latency_baseline = latency
            else:
                if latency > self._latency_baseline * 2.0:
                    with self._cond:
                        new_max = max(self._min_concurrency, self._max_concurrency - 1)
                        if new_max < self._max_concurrency:
                            logger.warning(
                                "Adaptive backpressure: downstream latency increased "
                                "(%.2fs vs baseline %.2fs). Reducing max concurrency to %d.",
                                latency,
                                self._latency_baseline,
                                new_max,
                            )
                            self._max_concurrency = new_max
                elif latency <= self._latency_baseline * 1.2:
                    with self._cond:
                        new_max = min(self._initial_concurrency, self._max_concurrency + 1)
                        if new_max > self._max_concurrency:
                            logger.info(
                                "Adaptive backpressure: downstream latency recovered. "
                                "Increasing max concurrency to %d.",
                                new_max,
                            )
                            self._max_concurrency = new_max
                            self._cond.notify_all()
                            increased = True

                self._latency_baseline = 0.8 * self._latency_baseline + 0.2 * latency

        if increased and self._async_cond is not None and self._async_loop is not None:
            async_cond = self._async_cond

            async def _wake() -> None:
                async with async_cond:
                    async_cond.notify_all()

            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is self._async_loop:
                running.create_task(_wake())


async def _fetch_study_keys_async(sdk: AsyncImednetFacade) -> list[str]:
    """Fetch all study keys through the async studies endpoint or facade method."""
    studies_ep: Any = None
    if isinstance(sdk, NonCallableMock):
        mock_children = getattr(sdk, "_mock_children", {})
        obj_vars = vars(sdk)
        if "studies" in mock_children or "studies" in obj_vars:
            studies_ep = sdk.studies
    else:
        studies_ep = getattr(sdk, "studies", None)

    if studies_ep is not None and callable(getattr(studies_ep, "list", None)):
        raw = studies_ep.list()
        if hasattr(raw, "__aiter__"):
            studies_items = [item async for item in raw]
        elif inspect.isawaitable(raw):
            resolved = await raw
            studies_items = list(resolved) if isinstance(resolved, Iterable) else []
        elif isinstance(raw, Iterable):
            studies_items = list(raw)
        else:
            studies_items = []
    else:
        studies_items = list(await call_async_facade_method(sdk, "get_studies"))

    return [str(study.study_key) for study in studies_items]


def _validate_profile_key(profile: str) -> str:
    """Validate a profile map key against empty values and path traversal."""
    validated = validate_profile_name(profile)
    if validated is None:
        raise ValueError("Profile name must be a non-empty string.")
    return validated


def _validate_async_sdk(sdk: Any) -> AsyncImednetFacade:
    """Validate that *sdk* is an async SDK facade (or adapter/mock)."""
    if type(sdk).__name__ == "ImednetSDK" or (
        not isinstance(sdk, (SyncToAsyncFacadeAdapter, NonCallableMock))
        and not is_async_facade(sdk)
    ):
        raise TypeError(
            "AsyncMultiStudyOrchestrator requires an AsyncImednetSDK or AsyncImednetFacade "
            "instance; for synchronous ImednetSDK, use MultiStudyOrchestrator(sdk)."
        )
    return sdk  # type: ignore[no-any-return]


def _validate_sync_sdk(sdk: Any) -> ImednetFacade:
    """Validate that *sdk* is a synchronous SDK facade."""
    if is_async_facade(sdk):
        raise TypeError(
            "MultiStudyOrchestrator requires a synchronous ImednetSDK or ImednetFacade "
            "instance; for AsyncImednetSDK, use AsyncMultiStudyOrchestrator(sdk)."
        )
    return sdk  # type: ignore[no-any-return]


def _matches_target_filters(
    target: StudyTarget,
    whitelist: set[str] | None,
    blacklist: set[str] | None,
) -> bool:
    """Return True when *target* passes optional whitelist/blacklist filtering."""
    if whitelist:
        return target.study_key in whitelist or target.result_key in whitelist
    if blacklist:
        return target.study_key not in blacklist and target.result_key not in blacklist
    return True


def _build_orchestrator_result(
    *,
    status: str,
    data: Any | None,
    error: str | None,
    duration: float,
    target: StudyTarget,
    resolved_base_url: str | None,
) -> OrchestratorResult:
    """Construct an :class:`OrchestratorResult` preserving legacy keys for unprofiled runs."""
    result = OrchestratorResult(
        status=status,
        data=data,
        error=error,
        duration_seconds=round(duration, _DURATION_PRECISION),
    )
    if target.profile is not None or target.base_url is not None:
        result["profile"] = target.profile
        result["base_url"] = resolved_base_url
    return result


async def _close_resolved_sdk(profile: str, resolved_sdk: AsyncImednetFacade) -> None:
    """Close a resolver-created SDK client without masking pipeline outcomes."""
    try:
        if isinstance(resolved_sdk, SyncToAsyncFacadeAdapter):
            close_fn = getattr(resolved_sdk.sync_sdk, "close", None)
            if callable(close_fn):
                close_fn()
            return
        aclose_fn = getattr(resolved_sdk, "aclose", None)
        if callable(aclose_fn):
            maybe_awaitable = aclose_fn()
            if inspect.isawaitable(maybe_awaitable):
                await maybe_awaitable
            return
        close_fn = getattr(resolved_sdk, "close", None)
        if callable(close_fn):
            close_fn()
    except Exception as exc:
        logger.warning(
            "Failed to close resolver-created SDK for profile %r: %s",
            profile,
            repr(exc),
            exc_info=exc,
        )


async def _abort_pending_tasks(
    pending: set[asyncio.Task[Any]],
    task_to_meta: Mapping[asyncio.Task[Any], tuple[StudyTarget, str | None]],
    start_times: Mapping[asyncio.Task[Any], float],
    results: dict[str, OrchestratorResult],
    timeout_seconds: float,
) -> None:
    """Cancel timed-out tasks, record timeout failures, and await cancellation."""
    logger.error(
        "Global orchestration timeout (%.2fs) reached. Aborting pending studies.",
        timeout_seconds,
    )
    for task in pending:
        task.cancel()
        target, resolved_base_url = task_to_meta[task]
        duration = time.monotonic() - start_times[task]
        results[target.result_key] = _build_orchestrator_result(
            status="FAILED",
            data=None,
            error="TimeoutError: Global orchestration timeout reached.",
            duration=duration,
            target=target,
            resolved_base_url=resolved_base_url,
        )
    await asyncio.gather(*pending, return_exceptions=True)


async def _close_resolved_sdks(resolved_sdks: Mapping[str, AsyncImednetFacade]) -> None:
    """Close each unique resolver-created SDK client in *resolved_sdks*."""
    closed_ids: set[int] = set()
    for profile, resolved_sdk in resolved_sdks.items():
        close_target: Any = (
            resolved_sdk.sync_sdk
            if isinstance(resolved_sdk, SyncToAsyncFacadeAdapter)
            else resolved_sdk
        )
        target_id = id(close_target)
        if target_id in closed_ids:
            continue
        closed_ids.add(target_id)
        await _close_resolved_sdk(profile, resolved_sdk)


class AsyncMultiStudyOrchestrator:
    """Canonical asynchronous multi-study pipeline engine.

    Executes asynchronous pipeline coroutines concurrently across active clinical
    studies resolved via :class:`~imednet.spi.facade.AsyncImednetFacade`, enforcing
    per-task ``study_context`` and ``profile_context`` isolation, adaptive
    latency-based backpressure, and fault isolation.
    """

    def __init__(
        self,
        sdk: AsyncImednetFacade | Mapping[str, AsyncImednetFacade] | None = None,
        max_workers: int = 4,
        *,
        sdks: Mapping[str, AsyncImednetFacade] | None = None,
        profile_resolver: Callable[[str], AsyncImednetFacade] | None = None,
        close_resolved_sdks: bool = True,
    ) -> None:
        """Initialize the asynchronous multi-study orchestrator.

        Args:
            sdk: An initialized :class:`AsyncImednetSDK` / :class:`AsyncImednetFacade`,
                or a mapping of ``profile -> AsyncImednetFacade``.
            max_workers: Maximum number of concurrent study tasks. Defaults to 4.
            sdks: Optional mapping of ``profile -> AsyncImednetFacade``.
            profile_resolver: Optional callable resolving a profile name to an async SDK facade.
            close_resolved_sdks: Whether to automatically close SDKs created by
                ``profile_resolver`` at the end of each :meth:`execute_pipeline` run.
                Defaults to ``True``. Caller-owned SDKs passed via ``sdk`` or ``sdks``
                are never closed.
        """
        if max_workers < 1:
            raise ValueError(f"max_workers must be >= 1, got {max_workers}")

        resolved_sdks: Mapping[str, AsyncImednetFacade] | None = sdks
        single_sdk: AsyncImednetFacade | None = None
        if isinstance(sdk, Mapping) and not isinstance(sdk, NonCallableMock):
            if resolved_sdks is not None:
                raise ValueError(
                    "Pass profile SDKs via either the 'sdk' mapping or 'sdks', not both."
                )
            resolved_sdks = sdk
        elif sdk is not None:
            if resolved_sdks is not None:
                raise ValueError("Cannot provide both a single 'sdk' and a 'sdks' mapping.")
            single_sdk = _validate_async_sdk(sdk)

        if single_sdk is None and resolved_sdks is None and profile_resolver is None:
            raise ValueError("Either 'sdk', 'sdks', or 'profile_resolver' must be provided.")

        validated_profile_sdks: dict[str, AsyncImednetFacade] | None = None
        if resolved_sdks is not None:
            validated_profile_sdks = {
                _validate_profile_key(profile): _validate_async_sdk(profile_sdk)
                for profile, profile_sdk in resolved_sdks.items()
            }
            if not validated_profile_sdks and profile_resolver is None:
                raise ValueError("'sdks' mapping must not be empty.")

        self._sdk: AsyncImednetFacade | None = single_sdk
        self._profile_sdks: dict[str, AsyncImednetFacade] | None = validated_profile_sdks
        self._profile_resolver: Callable[[str], AsyncImednetFacade] | None = profile_resolver
        self._close_resolved_sdks = close_resolved_sdks
        self._max_workers = max_workers

    @property
    def sdk(self) -> AsyncImednetFacade:
        """The shared read-only asynchronous SDK facade for single-SDK orchestrators."""
        if self._sdk is None:
            raise ValueError(
                "Multi-profile orchestrator has no single bound SDK; use profile_sdks instead."
            )
        return self._sdk

    @property
    def profile_sdks(self) -> Mapping[str, AsyncImednetFacade]:
        """Mapping of profile names to bound asynchronous SDK facades."""
        return dict(self._profile_sdks) if self._profile_sdks is not None else {}

    @property
    def max_workers(self) -> int:
        """Maximum number of concurrent study tasks."""
        return self._max_workers

    def _resolve_sdk_for_target(
        self,
        target: StudyTarget,
        *,
        resolved_cache: dict[str, AsyncImednetFacade] | None = None,
    ) -> AsyncImednetFacade:
        """Return the asynchronous SDK facade bound to *target*."""
        if target.profile is None:
            if self._sdk is None:
                raise ValueError(
                    f"StudyTarget {target.study_key!r} must specify a profile in multi-profile mode."
                )
            return self._sdk
        if self._profile_sdks is not None and target.profile in self._profile_sdks:
            return self._profile_sdks[target.profile]
        if resolved_cache is not None and target.profile in resolved_cache:
            return resolved_cache[target.profile]
        if self._profile_resolver is not None:
            resolved = _validate_async_sdk(self._profile_resolver(target.profile))
            if resolved_cache is not None:
                resolved_cache[target.profile] = resolved
            return resolved
        raise KeyError(f"Unknown profile {target.profile!r} for study {target.study_key!r}.")

    async def resolve_active_studies(
        self,
        whitelist: set[str] | None = None,
        blacklist: set[str] | None = None,
    ) -> list[str]:
        """Asynchronously query the iMednet study registry and apply filtering rules."""
        if whitelist and blacklist:
            raise FilterConflictError(whitelist=whitelist, blacklist=blacklist)

        if self._sdk is None:
            targets = await self.resolve_study_targets(whitelist=whitelist, blacklist=blacklist)
            return [target.result_key for target in targets]

        all_studies = await _fetch_study_keys_async(self._sdk)
        logger.debug("Resolved %d studies from registry.", len(all_studies))

        if whitelist:
            filtered = [study_key for study_key in all_studies if study_key in whitelist]
            logger.info(
                "Whitelist filter applied: %d/%d studies selected.",
                len(filtered),
                len(all_studies),
            )
            return filtered

        if blacklist:
            filtered = [study_key for study_key in all_studies if study_key not in blacklist]
            logger.info(
                "Blacklist filter applied: %d/%d studies selected.",
                len(filtered),
                len(all_studies),
            )
            return filtered

        return all_studies

    async def resolve_study_targets(
        self,
        whitelist: set[str] | None = None,
        blacklist: set[str] | None = None,
        *,
        targets: Sequence[StudyTarget] | None = None,
    ) -> list[StudyTarget]:
        """Resolve filtered :class:`StudyTarget` descriptors across configured SDKs."""
        if whitelist and blacklist:
            raise FilterConflictError(whitelist=whitelist, blacklist=blacklist)

        if targets is not None:
            return [
                target
                for target in targets
                if _matches_target_filters(target, whitelist, blacklist)
            ]

        if self._profile_sdks is not None:
            semaphore = asyncio.Semaphore(self._max_workers)

            async def _discover_profile_targets(
                profile: str,
                profile_sdk: AsyncImednetFacade,
            ) -> list[StudyTarget]:
                async with semaphore:
                    study_keys = await _fetch_study_keys_async(profile_sdk)
                gov_target: Any = (
                    profile_sdk.sync_sdk
                    if isinstance(profile_sdk, SyncToAsyncFacadeAdapter)
                    else profile_sdk
                )
                base_url = extract_sdk_base_url(gov_target)
                profile_targets: list[StudyTarget] = []
                for study_key in study_keys:
                    candidate = StudyTarget(
                        study_key=study_key,
                        profile=profile,
                        base_url=base_url,
                    )
                    if _matches_target_filters(candidate, whitelist, blacklist):
                        profile_targets.append(candidate)
                return profile_targets

            per_profile_targets = await asyncio.gather(
                *(
                    _discover_profile_targets(profile, profile_sdk)
                    for profile, profile_sdk in self._profile_sdks.items()
                ),
                return_exceptions=False,
            )
            return [target for group in per_profile_targets for target in group]

        if self._sdk is not None:
            active_studies = await self.resolve_active_studies(
                whitelist=whitelist,
                blacklist=blacklist,
            )
            return [StudyTarget(study_key=study_key) for study_key in active_studies]

        return []

    def _prepare_target_execution(
        self,
        target: StudyTarget,
        *,
        resolved_cache: dict[str, AsyncImednetFacade],
    ) -> tuple[StudyTarget, AsyncImednetFacade, Any, str | None, StudyContextLogAdapter]:
        """Resolve SDK, validate normalized origin, and build logger for *target*."""
        target_sdk = self._resolve_sdk_for_target(
            target,
            resolved_cache=resolved_cache,
        )
        gov_target: Any = (
            target_sdk.sync_sdk if isinstance(target_sdk, SyncToAsyncFacadeAdapter) else target_sdk
        )
        sdk_base_url = extract_sdk_base_url(gov_target)
        if (
            target.base_url is not None
            and sdk_base_url is not None
            and normalize_cache_origin(target.base_url) != normalize_cache_origin(sdk_base_url)
        ):
            raise OriginMismatchError(
                study_key=target.study_key,
                profile=target.profile,
                target_base_url=target.base_url,
                sdk_base_url=sdk_base_url,
            )
        resolved_base_url = target.base_url or sdk_base_url
        effective_profile = (
            target.profile or extract_sdk_profile(gov_target) or get_profile_context()
        )
        log_base_url = (
            resolved_base_url
            if (target.profile is not None or target.base_url is not None)
            else None
        )
        study_logger = make_study_logger(
            target.study_key,
            profile=effective_profile,
            base_url=log_base_url,
        )
        return (target, target_sdk, gov_target, resolved_base_url, study_logger)

    async def execute_pipeline(
        self,
        pipeline_func: (AsyncStudyWorkerCallable[T_Output] | Callable[..., Awaitable[T_Output]]),
        whitelist: set[str] | None = None,
        blacklist: set[str] | None = None,
        *args: Any,
        targets: Sequence[StudyTarget] | None = None,
        **kwargs: Any,
    ) -> dict[str, OrchestratorResult]:
        """Asynchronously execute a pipeline coroutine concurrently across resolved studies."""
        target_studies = await self.resolve_study_targets(
            whitelist=whitelist,
            blacklist=blacklist,
            targets=targets,
        )

        logger.info(
            "Initiating parallel pipeline execution across %d clinical studies "
            "with max_workers=%d.",
            len(target_studies),
            self._max_workers,
        )

        if not target_studies:
            return {}

        results: dict[str, OrchestratorResult] = {}
        start_times: dict[asyncio.Task[Any], float] = {}
        task_to_meta: dict[asyncio.Task[Any], tuple[StudyTarget, str | None]] = {}
        resolved_profile_sdks: dict[str, AsyncImednetFacade] = {}
        limiter = AdaptiveConcurrencyLimiter(self._max_workers)
        timeout_seconds = 300.0

        async def _run_study_task(
            target: StudyTarget,
            target_sdk: AsyncImednetFacade,
            gov_target: Any,
            resolved_base_url: str | None,
            study_logger: StudyContextLogAdapter,
        ) -> T_Output:
            await limiter.acquire_async()
            try:
                with (
                    _sdk_governance_context(gov_target),
                    _study_context(target.study_key),
                    _profile_context(target.profile)
                    if target.profile is not None
                    else nullcontext(),
                ):
                    base_token = (
                        set_base_url_context(resolved_base_url)
                        if resolved_base_url is not None
                        and get_base_url_context() != resolved_base_url
                        else None
                    )
                    try:
                        return await pipeline_func(
                            target.study_key,
                            target_sdk,
                            study_logger,
                            *args,
                            **kwargs,
                        )
                    finally:
                        if base_token is not None:
                            reset_base_url_context(base_token)
            finally:
                await limiter.release_async()

        try:
            prepared_targets = [
                self._prepare_target_execution(target, resolved_cache=resolved_profile_sdks)
                for target in target_studies
            ]

            for (
                target,
                target_sdk,
                gov_target,
                resolved_base_url,
                study_logger,
            ) in prepared_targets:
                task: asyncio.Task[Any] = asyncio.create_task(
                    _run_study_task(
                        target,
                        target_sdk,
                        gov_target,
                        resolved_base_url,
                        study_logger,
                    )
                )
                task_to_meta[task] = (target, resolved_base_url)
                start_times[task] = time.monotonic()

            done, pending = await asyncio.wait(
                task_to_meta.keys(),
                timeout=timeout_seconds,
            )

            for task in done:
                target, resolved_base_url = task_to_meta[task]
                result_key = target.result_key
                duration = time.monotonic() - start_times[task]
                limiter.record_latency(duration)
                try:
                    data = task.result()
                    results[result_key] = _build_orchestrator_result(
                        status="SUCCESS",
                        data=data,
                        error=None,
                        duration=duration,
                        target=target,
                        resolved_base_url=resolved_base_url,
                    )
                    logger.info(
                        "[%s] Pipeline completed successfully in %.2fs.",
                        result_key,
                        duration,
                    )
                except Exception as exc:
                    results[result_key] = _build_orchestrator_result(
                        status="FAILED",
                        data=None,
                        error=repr(exc),
                        duration=duration,
                        target=target,
                        resolved_base_url=resolved_base_url,
                    )
                    logger.error(
                        "[%s] Pipeline execution failed after %.2fs: %s",
                        result_key,
                        duration,
                        repr(exc),
                        exc_info=exc,
                    )

            if pending:
                await _abort_pending_tasks(
                    pending,
                    task_to_meta,
                    start_times,
                    results,
                    timeout_seconds,
                )

            return results
        finally:
            if self._close_resolved_sdks and resolved_profile_sdks:
                await _close_resolved_sdks(resolved_profile_sdks)


class MultiStudyOrchestrator:
    """Synchronous multi-study orchestrator wrapping :class:`AsyncMultiStudyOrchestrator`.

    Strictly typed against :class:`~imednet.spi.facade.ImednetFacade` while sharing
    the canonical async execution, study filtering, context isolation, and adaptive
    backpressure engine. Safely executes even when called from an active event loop
    in Jupyter or Pyodide.
    """

    def __init__(
        self,
        sdk: ImednetFacade | Mapping[str, ImednetFacade] | None = None,
        max_workers: int = 4,
        *,
        sdks: Mapping[str, ImednetFacade] | None = None,
        profile_resolver: Callable[[str], ImednetFacade] | None = None,
        close_resolved_sdks: bool = True,
    ) -> None:
        """Initialize the multi-study orchestrator.

        Args:
            sdk: An initialized synchronous :class:`ImednetSDK` / :class:`ImednetFacade`,
                or a mapping of ``profile -> ImednetFacade``.
            max_workers: Maximum number of concurrent worker threads. Defaults to 4.
            sdks: Optional mapping of ``profile -> ImednetFacade``.
            profile_resolver: Optional callable resolving a profile name to a sync SDK facade.
            close_resolved_sdks: Whether to automatically close SDKs created by
                ``profile_resolver`` at the end of each :meth:`execute_pipeline` run.
                Defaults to ``True``. Caller-owned SDKs passed via ``sdk`` or ``sdks``
                are never closed.

        Raises:
            ValueError: If ``max_workers < 1`` or SDK configuration is invalid.
            TypeError: If an :class:`AsyncImednetSDK` or async facade is provided.
        """
        if max_workers < 1:
            raise ValueError(f"max_workers must be >= 1, got {max_workers}")

        resolved_sdks: Mapping[str, ImednetFacade] | None = sdks
        single_sdk: ImednetFacade | None = None
        if isinstance(sdk, Mapping) and not isinstance(sdk, NonCallableMock):
            if resolved_sdks is not None:
                raise ValueError(
                    "Pass profile SDKs via either the 'sdk' mapping or 'sdks', not both."
                )
            resolved_sdks = sdk
        elif sdk is not None:
            if resolved_sdks is not None:
                raise ValueError("Cannot provide both a single 'sdk' and a 'sdks' mapping.")
            single_sdk = _validate_sync_sdk(sdk)

        if single_sdk is None and resolved_sdks is None and profile_resolver is None:
            raise ValueError("Either 'sdk', 'sdks', or 'profile_resolver' must be provided.")

        self._sdk: ImednetFacade | None = single_sdk
        self._profile_sdks: dict[str, ImednetFacade] | None = None
        self._max_workers = max_workers
        self._adapter: SyncToAsyncFacadeAdapter | None = None

        adapted_sdks: dict[str, AsyncImednetFacade] | None = None
        if resolved_sdks is not None:
            validated_sync_sdks = {
                _validate_profile_key(profile): _validate_sync_sdk(profile_sdk)
                for profile, profile_sdk in resolved_sdks.items()
            }
            if not validated_sync_sdks and profile_resolver is None:
                raise ValueError("'sdks' mapping must not be empty.")
            self._profile_sdks = validated_sync_sdks
            offload_discovery = len(validated_sync_sdks) > 1
            adapted_sdks = {
                profile: SyncToAsyncFacadeAdapter(
                    profile_sdk,
                    offload_threads=offload_discovery,
                )
                for profile, profile_sdk in validated_sync_sdks.items()
            }

        adapted_resolver: Callable[[str], AsyncImednetFacade] | None = None
        if profile_resolver is not None:

            def _adapt_profile_sdk(profile: str) -> AsyncImednetFacade:
                resolved = _validate_sync_sdk(profile_resolver(profile))
                return SyncToAsyncFacadeAdapter(resolved, offload_threads=False)

            adapted_resolver = _adapt_profile_sdk

        if single_sdk is not None:
            self._adapter = SyncToAsyncFacadeAdapter(single_sdk, offload_threads=False)

        self._async_orchestrator = AsyncMultiStudyOrchestrator(
            self._adapter,
            max_workers=max_workers,
            sdks=adapted_sdks,
            profile_resolver=adapted_resolver,
            close_resolved_sdks=close_resolved_sdks,
        )

    @property
    def sdk(self) -> ImednetFacade:
        """The shared read-only synchronous SDK facade for single-SDK orchestrators."""
        if self._sdk is None:
            raise ValueError(
                "Multi-profile orchestrator has no single bound SDK; use profile_sdks instead."
            )
        return self._sdk

    @property
    def profile_sdks(self) -> Mapping[str, ImednetFacade]:
        """Mapping of profile names to bound synchronous SDK facades."""
        return dict(self._profile_sdks) if self._profile_sdks is not None else {}

    @property
    def max_workers(self) -> int:
        """Maximum number of concurrent worker threads."""
        return self._max_workers

    def resolve_active_studies(
        self,
        whitelist: set[str] | None = None,
        blacklist: set[str] | None = None,
    ) -> list[str]:
        """Query the iMednet registry and apply whitelist/blacklist filtering rules."""
        return run_sync_over_async(
            lambda: self._async_orchestrator.resolve_active_studies(
                whitelist=whitelist,
                blacklist=blacklist,
            )
        )

    def resolve_study_targets(
        self,
        whitelist: set[str] | None = None,
        blacklist: set[str] | None = None,
        *,
        targets: Sequence[StudyTarget] | None = None,
    ) -> list[StudyTarget]:
        """Resolve filtered :class:`StudyTarget` descriptors across configured SDKs."""
        return run_sync_over_async(
            lambda: self._async_orchestrator.resolve_study_targets(
                whitelist=whitelist,
                blacklist=blacklist,
                targets=targets,
            )
        )

    def execute_pipeline(
        self,
        pipeline_func: (StudyWorkerCallable[T_Output] | Callable[..., T_Output]),
        whitelist: set[str] | None = None,
        blacklist: set[str] | None = None,
        *args: Any,
        targets: Sequence[StudyTarget] | None = None,
        **kwargs: Any,
    ) -> dict[str, OrchestratorResult]:
        """Execute a synchronous pipeline function concurrently across resolved studies."""
        fallback_sync_sdk = self._sdk

        async def _async_worker(
            study_key: str,
            adapted_sdk: AsyncImednetFacade,
            study_logger: StudyContextLogAdapter,
            *worker_args: Any,
            **worker_kwargs: Any,
        ) -> T_Output:
            worker_sync_sdk: Any = (
                adapted_sdk.sync_sdk
                if isinstance(adapted_sdk, SyncToAsyncFacadeAdapter)
                else fallback_sync_sdk
            )
            return await maybe_to_thread(
                pipeline_func,
                study_key,
                worker_sync_sdk,
                study_logger,
                *worker_args,
                **worker_kwargs,
            )

        return run_sync_over_async(
            lambda: self._async_orchestrator.execute_pipeline(
                _async_worker,
                whitelist,
                blacklist,
                *args,
                targets=targets,
                **kwargs,
            )
        )


__all__ = ["AsyncMultiStudyOrchestrator", "MultiStudyOrchestrator"]
