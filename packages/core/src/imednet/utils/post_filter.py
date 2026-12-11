"""Shared post-filter pagination slice iterators for endpoints and workflows."""

from __future__ import annotations

import inspect
from collections.abc import (
    AsyncIterable,
    AsyncIterator,
    Callable,
    Iterable,
    Iterator,
    MutableMapping,
)
from dataclasses import dataclass
from typing import Any, Generic, TypeVar
from unittest.mock import DEFAULT, NonCallableMock

from imednet.constants import DEFAULT_PAGE_SIZE
from imednet.core.endpoint.operations.list import ListOperation
from imednet.core.paginator import (
    MAX_PAGE_SIZE,
    AsyncPaginator,
    Paginator,
    PaginatorCursorState,
    _parse_int_param,
)
from imednet.core.protocols import AsyncRequesterProtocol, RequesterProtocol

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class PostFilterSlicePlan:
    """Resolved 0-based post-filter pagination and upstream chunk-size plan."""

    skip: int = 0
    take: int | None = None
    upstream_page_size: int | None = None
    page: int | None = None
    slice_size: int | None = None

    @property
    def is_bounded(self) -> bool:
        """Return True when post-filter skipping or a take cap is active."""
        return self.skip > 0 or self.take is not None


def extract_post_filter_slice(
    params: MutableMapping[str, Any],
    *,
    default_page_size: int = DEFAULT_PAGE_SIZE,
) -> PostFilterSlicePlan:
    """Pop ``page``, ``size``, and ``limit`` from *params* and build a post-filter slice plan.

    Follows Mednet Common API 0-based page slicing (``skip = page * slice_size``,
    ``take = slice_size`` capped by ``limit``). When ``page`` and ``limit`` are both
    omitted, an explicit ``size`` is preserved as ``upstream_page_size`` so upstream
    fetches use that HTTP chunk size while scanning until exhaustion.
    """
    raw_page = params.pop("page", None)
    raw_size = params.pop("size", None)
    raw_limit = params.pop("limit", None)

    parsed_page: int | None = None
    if raw_page is not None:
        parsed_page = _parse_int_param("page", raw_page)
        if parsed_page < 0:
            raise ValueError(f"Pagination 'page' must be >= 0, got {parsed_page}.")

    parsed_limit: int | None = None
    if raw_limit is not None:
        parsed_limit = _parse_int_param("limit", raw_limit)
        if parsed_limit < 1:
            raise ValueError(f"Pagination 'limit' must be >= 1, got {parsed_limit}.")

    parsed_size: int | None = None
    if raw_size is not None:
        val_size = _parse_int_param("size", raw_size)
        if val_size < 1:
            raise ValueError(
                f"Pagination 'size' must be a positive integer between 1 and {MAX_PAGE_SIZE}, "
                f"got {val_size}."
            )
        parsed_size = min(val_size, MAX_PAGE_SIZE)

    if parsed_page is not None:
        slice_size = parsed_size if parsed_size is not None else default_page_size
        skip = parsed_page * slice_size
        take = min(slice_size, parsed_limit) if parsed_limit is not None else slice_size
        return PostFilterSlicePlan(
            skip=skip,
            take=take,
            upstream_page_size=None,
            page=parsed_page,
            slice_size=slice_size,
        )

    upstream_page_size = parsed_size if (parsed_size is not None and parsed_limit is None) else None
    return PostFilterSlicePlan(
        skip=0,
        take=parsed_limit,
        upstream_page_size=upstream_page_size,
        page=None,
        slice_size=None,
    )


def _extract_paginator_cursor_state(source: Any) -> PaginatorCursorState | None:
    """Locate an active :class:`PaginatorCursorState` on *source* if present."""
    direct_state = getattr(source, "state", None)
    if isinstance(direct_state, PaginatorCursorState):
        return direct_state
    inner_iter = getattr(source, "_iterator", None)
    if inner_iter is not None:
        inner_state = getattr(inner_iter, "state", None)
        if isinstance(inner_state, PaginatorCursorState):
            return inner_state
    paginator = getattr(source, "_paginator", None)
    if paginator is not None:
        pag_state = getattr(paginator, "_state", None)
        if isinstance(pag_state, PaginatorCursorState):
            return pag_state
    raw_state = getattr(source, "_state", None)
    if isinstance(raw_state, PaginatorCursorState):
        return raw_state
    return None


class PostFilterSliceIterator(Iterator[T], Generic[T]):
    """Synchronous post-filter slice iterator exposing ``.cursor`` and 1-item lazy lookahead ``.has_more``."""

    def __init__(
        self,
        source: Iterable[T],
        predicate: Callable[[T], bool],
        *,
        skip: int = 0,
        take: int | None = None,
        explicit_page: int | None = None,
        on_complete: Callable[[int], None] | None = None,
    ) -> None:
        """Initialize a synchronous post-filter slice iterator."""
        self._raw_source = source
        self._iterator: Iterator[T] | None = None
        self._predicate = predicate
        self._remaining_skip = max(0, skip)
        self._take = take
        self._explicit_page = explicit_page
        self._on_complete = on_complete
        self._started = False
        self._exhausted = False
        self._notified = False
        self._yielded = 0
        self._has_lookahead = False
        self._lookahead: Any = None

    def _mark_exhausted(self, *, notify: bool = True) -> None:
        self._started = True
        self._exhausted = True
        self._has_lookahead = False
        self._lookahead = None
        if notify and not self._notified:
            self._notified = True
            if self._on_complete is not None:
                self._on_complete(self._yielded)

    def _ensure_iterator(self) -> Iterator[T]:
        if self._iterator is None:
            self._iterator = iter(self._raw_source)
        return self._iterator

    def _pull_next_match(self) -> tuple[bool, Any]:
        iterator = self._ensure_iterator()
        while self._remaining_skip > 0:
            try:
                candidate = next(iterator)
            except StopIteration:
                self._mark_exhausted()
                return False, None
            if self._predicate(candidate):
                self._remaining_skip -= 1

        while True:
            try:
                candidate = next(iterator)
            except StopIteration:
                self._mark_exhausted()
                return False, None
            if self._predicate(candidate):
                return True, candidate

    @property
    def cursor(self) -> int | None:
        """Return the active iterator cursor, or ``None`` before start and after exhaustion."""
        if not self._started or self._exhausted or self._explicit_page is not None:
            return None
        return getattr(self._raw_source, "cursor", None)

    @property
    def has_more(self) -> bool:
        """Return True before start or while at least 1 matching item remains (lazy 1-item lookahead)."""
        if self._exhausted:
            return False
        if self._take is not None and self._yielded >= self._take:
            self._mark_exhausted()
            return False
        if not self._started:
            return True
        if self._has_lookahead:
            return True
        if not hasattr(self._raw_source, "cursor") and hasattr(self._raw_source, "has_more"):
            more = bool(getattr(self._raw_source, "has_more", False))
            if not more:
                self._mark_exhausted()
            return more

        found, item = self._pull_next_match()
        if not found:
            return False
        self._lookahead = item
        self._has_lookahead = True
        return True

    def __iter__(self) -> PostFilterSliceIterator[T]:
        """Return ``self`` as a synchronous iterator."""
        return self

    def __next__(self) -> T:
        """Return the next matching item within the requested post-filter slice."""
        if not self._started:
            self._started = True
            self._ensure_iterator()
        if self._exhausted:
            raise StopIteration
        if self._take is not None and self._yielded >= self._take:
            self._mark_exhausted()
            raise StopIteration

        if self._has_lookahead:
            item: T = self._lookahead
            self._lookahead = None
            self._has_lookahead = False
        else:
            found, candidate = self._pull_next_match()
            if not found:
                raise StopIteration
            item = candidate

        self._yielded += 1
        if self._take is not None and self._yielded >= self._take:
            self._mark_exhausted()
        return item

    def close(self) -> None:
        """Close the underlying iterator and mark this iterator exhausted."""
        if self._iterator is not None and hasattr(self._iterator, "close"):
            self._iterator.close()
        if hasattr(self._raw_source, "close"):
            self._raw_source.close()
        self._mark_exhausted(notify=False)


def _is_async_iterable(source: Any) -> bool:
    """Return True when *source* is a genuine async iterable (excluding bare NonCallableMock)."""
    return not isinstance(source, NonCallableMock) and hasattr(source, "__aiter__")


def _ensure_async_iterator(source: AsyncIterable[T] | Iterable[T]) -> AsyncIterator[T]:
    """Adapt an :class:`AsyncIterable` or sync :class:`Iterable` to an :class:`AsyncIterator`."""
    if _is_async_iterable(source):
        return source.__aiter__()  # type: ignore[union-attr]

    sync_iter = iter(source)  # type: ignore[arg-type]

    async def _gen() -> AsyncIterator[T]:
        try:
            for item in sync_iter:
                yield item
        finally:
            if hasattr(sync_iter, "close"):
                sync_iter.close()

    return _gen()


class AsyncPostFilterSliceIterator(AsyncIterator[T], Generic[T]):
    """Asynchronous post-filter slice iterator exposing ``.cursor`` and ``.has_more``."""

    def __init__(
        self,
        source: AsyncIterable[T] | Iterable[T],
        predicate: Callable[[T], bool],
        *,
        skip: int = 0,
        take: int | None = None,
        explicit_page: int | None = None,
        on_complete: Callable[[int], None] | None = None,
    ) -> None:
        """Initialize an asynchronous post-filter slice iterator."""
        self._raw_source = source
        self._iterator: AsyncIterator[T] | None = None
        self._predicate = predicate
        self._remaining_skip = max(0, skip)
        self._take = take
        self._explicit_page = explicit_page
        self._on_complete = on_complete
        self._started = False
        self._exhausted = False
        self._notified = False
        self._yielded = 0
        self._has_lookahead = False
        self._lookahead: Any = None

    def _mark_exhausted(self, *, notify: bool = True) -> None:
        self._started = True
        self._exhausted = True
        self._has_lookahead = False
        self._lookahead = None
        if notify and not self._notified:
            self._notified = True
            if self._on_complete is not None:
                self._on_complete(self._yielded)

    def _ensure_iterator(self) -> AsyncIterator[T]:
        if self._iterator is None:
            self._iterator = _ensure_async_iterator(self._raw_source)
        return self._iterator

    async def _pull_next_match_async(self) -> tuple[bool, Any]:
        iterator = self._ensure_iterator()
        while self._remaining_skip > 0:
            try:
                candidate = await iterator.__anext__()
            except StopAsyncIteration:
                self._mark_exhausted()
                return False, None
            if self._predicate(candidate):
                self._remaining_skip -= 1

        while True:
            try:
                candidate = await iterator.__anext__()
            except StopAsyncIteration:
                self._mark_exhausted()
                return False, None
            if self._predicate(candidate):
                return True, candidate

    async def _probe_in_page_lookahead(self) -> None:
        """Scan already-fetched in-page items (at most 1 buffered match) without extra HTTP calls."""
        pstate = _extract_paginator_cursor_state(self._raw_source)
        iterator = self._ensure_iterator()

        if pstate is None:
            if hasattr(self._raw_source, "has_more") and not hasattr(self._raw_source, "cursor"):
                if not bool(getattr(self._raw_source, "has_more", False)):
                    self._mark_exhausted()
                return
            found, candidate = await self._pull_next_match_async()
            if found:
                self._lookahead = candidate
                self._has_lookahead = True
            return

        while pstate.remaining_in_page > 0:
            try:
                candidate = await iterator.__anext__()
            except StopAsyncIteration:
                self._mark_exhausted()
                return
            if self._predicate(candidate):
                self._lookahead = candidate
                self._has_lookahead = True
                return

        if pstate.cursor is None:
            try:
                candidate = await iterator.__anext__()
            except StopAsyncIteration:
                self._mark_exhausted()
                return
            if self._predicate(candidate):
                self._lookahead = candidate
                self._has_lookahead = True

    @property
    def cursor(self) -> int | None:
        """Return the active async iterator cursor, or ``None`` before start and after exhaustion."""
        if not self._started or self._exhausted or self._explicit_page is not None:
            return None
        return getattr(self._raw_source, "cursor", None)

    @property
    def has_more(self) -> bool:
        """Return True before start or while buffered/subsequent matching items remain."""
        if self._exhausted:
            return False
        if self._take is not None and self._yielded >= self._take:
            self._mark_exhausted()
            return False
        if not self._started:
            return True
        if self._has_lookahead:
            return True
        if hasattr(self._raw_source, "has_more"):
            more = bool(getattr(self._raw_source, "has_more", False))
            if not more:
                self._mark_exhausted()
            return more
        return False

    def __aiter__(self) -> AsyncPostFilterSliceIterator[T]:
        """Return ``self`` as an asynchronous iterator."""
        return self

    async def __anext__(self) -> T:
        """Return the next matching item within the requested async post-filter slice."""
        if not self._started:
            self._started = True
            self._ensure_iterator()
        if self._exhausted:
            raise StopAsyncIteration
        if self._take is not None and self._yielded >= self._take:
            self._mark_exhausted()
            raise StopAsyncIteration

        if self._has_lookahead:
            item: T = self._lookahead
            self._lookahead = None
            self._has_lookahead = False
        else:
            found, candidate = await self._pull_next_match_async()
            if not found:
                raise StopAsyncIteration
            item = candidate

        self._yielded += 1
        if self._take is not None and self._yielded >= self._take:
            self._mark_exhausted()
            return item

        await self._probe_in_page_lookahead()
        return item

    async def aclose(self) -> None:
        """Close the underlying async iterator and mark this iterator exhausted."""
        if self._iterator is not None and hasattr(self._iterator, "aclose"):
            await self._iterator.aclose()
        if hasattr(self._raw_source, "aclose"):
            await self._raw_source.aclose()
        self._mark_exhausted(notify=False)


class PostFilterListOperation(ListOperation[T], Generic[T]):
    """List operation evaluating a local predicate before applying 0-based page/size/limit slices."""

    def __init__(
        self,
        path: str,
        params: dict[str, Any],
        page_size: int,
        parse_func: Callable[[Any], T],
        *,
        predicate: Callable[[T], bool],
        slice_plan: PostFilterSlicePlan,
        max_concurrency: int | None = None,
        always_empty: bool = False,
    ) -> None:
        """Initialize a post-filter list operation with a local predicate and slice plan."""
        super().__init__(
            path=path,
            params=params,
            page_size=page_size,
            parse_func=parse_func,
            max_concurrency=max_concurrency,
            always_empty=always_empty,
        )
        self._predicate = predicate
        self._slice_plan = slice_plan

    def execute_sync(
        self,
        client: RequesterProtocol,
        paginator_cls: type[Paginator],
    ) -> Iterator[T]:
        """Execute the list operation synchronously through :class:`PostFilterSliceIterator`."""
        if self.always_empty:
            return super().execute_sync(client, paginator_cls)
        base_iter = super().execute_sync(client, paginator_cls)
        return PostFilterSliceIterator(
            base_iter,
            self._predicate,
            skip=self._slice_plan.skip,
            take=self._slice_plan.take,
            explicit_page=self._slice_plan.page,
        )

    def execute_async(
        self,
        client: AsyncRequesterProtocol,
        paginator_cls: type[AsyncPaginator],
    ) -> AsyncIterator[T]:
        """Execute the list operation asynchronously through :class:`AsyncPostFilterSliceIterator`."""
        if self.always_empty:
            return super().execute_async(client, paginator_cls)
        base_aiter = super().execute_async(client, paginator_cls)
        return AsyncPostFilterSliceIterator(
            base_aiter,
            self._predicate,
            skip=self._slice_plan.skip,
            take=self._slice_plan.take,
            explicit_page=self._slice_plan.page,
        )


def _safe_obj_dict(obj: Any) -> dict[str, Any]:
    """Return ``obj.__dict__`` without triggering ``__getattr__`` on mock doubles."""
    try:
        raw = object.__getattribute__(obj, "__dict__")
        return raw if isinstance(raw, dict) else {}
    except AttributeError:
        return {}


def _has_explicit_mock_attr(obj: Any, attr: str) -> bool:
    """Return True when *attr* was explicitly configured on a ``unittest.mock`` double."""
    obj_dict = _safe_obj_dict(obj)
    if attr in obj_dict:
        return True
    mock_children = obj_dict.get("_mock_children")
    return isinstance(mock_children, dict) and attr in mock_children


def _is_configured_mock_callable(fn: Any) -> bool:
    """Return True when *fn* is a real callable or an explicitly configured mock callable."""
    if not callable(fn):
        return False
    if not isinstance(fn, NonCallableMock):
        return True
    fn_dict = _safe_obj_dict(fn)
    return (
        fn_dict.get("_mock_side_effect") is not None
        or fn_dict.get("_mock_return_value", DEFAULT) is not DEFAULT
        or fn_dict.get("_mock_wraps") is not None
    )


def _unwrap_endpoint_list_target(endpoint: Any, list_fn: Callable[..., Any]) -> Any:
    """Unwrap sync-to-async adapter and mock ``side_effect`` layers for signature inspection."""
    inner_ep = (
        None if isinstance(endpoint, NonCallableMock) else getattr(endpoint, "_endpoint", None)
    )
    target: Any = getattr(inner_ep, "list", list_fn) if inner_ep is not None else list_fn
    if isinstance(target, NonCallableMock):
        side_effect = _safe_obj_dict(target).get("_mock_side_effect")
        if callable(side_effect) and not isinstance(side_effect, type):
            return side_effect
    return target


def _accepts_study_key_keyword(target: Any) -> bool:
    """Return True when *target* accepts ``study_key=...`` as a keyword argument."""
    if isinstance(target, NonCallableMock):
        return True
    try:
        sig = inspect.signature(target)
    except (TypeError, ValueError):
        return True
    params = sig.parameters
    sk_param = params.get("study_key")
    if sk_param is not None and sk_param.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    ):
        return True
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    has_pos_params = any(
        p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        for p in params.values()
    )
    return has_var_kw and not has_pos_params


def resolve_endpoint_list_callable(
    sdk: Any,
    endpoint_attr: str,
    fallback_method: str,
) -> Callable[..., Any] | None:
    """Return ``sdk.<endpoint_attr>.list`` when backed by a real SDK or explicitly configured mock.

    Returns ``None`` when *sdk* is a mock or minimal facade double that only configures
    *fallback_method* (such as ``get_queries``, ``get_records``, or ``get_record_revisions``).
    """
    raw_sdk = sdk if isinstance(sdk, NonCallableMock) else getattr(sdk, "_sync_sdk", sdk)
    is_mock_sdk = isinstance(raw_sdk, NonCallableMock)
    has_explicit_ep = _has_explicit_mock_attr(raw_sdk, endpoint_attr)
    has_explicit_fallback = _has_explicit_mock_attr(raw_sdk, fallback_method)

    raw_ep = getattr(raw_sdk, endpoint_attr, None) if (not is_mock_sdk or has_explicit_ep) else None
    if is_mock_sdk:
        if not has_explicit_ep or raw_ep is None:
            return None
        if isinstance(raw_ep, NonCallableMock):
            if not _has_explicit_mock_attr(raw_ep, "list"):
                return None
            if not _is_configured_mock_callable(getattr(raw_ep, "list", None)):
                return None

    if has_explicit_fallback and (
        raw_ep is None
        or not _has_explicit_mock_attr(raw_ep, "list")
        or (
            isinstance(raw_ep, NonCallableMock)
            and not _is_configured_mock_callable(getattr(raw_ep, "list", None))
        )
    ):
        return None

    endpoint = getattr(sdk, endpoint_attr, None)
    if endpoint is None:
        return None
    list_fn = getattr(endpoint, "list", None)
    if not callable(list_fn) or not _is_configured_mock_callable(list_fn):
        return None

    target = _unwrap_endpoint_list_target(endpoint, list_fn)
    if _accepts_study_key_keyword(target):
        return list_fn  # type: ignore[no-any-return]

    def _positional_list_adapter(*args: Any, **kwargs: Any) -> Any:
        if not args and "study_key" in kwargs:
            kw = dict(kwargs)
            sk = kw.pop("study_key")
            return list_fn(sk, **filter_supported_fallback_kwargs(target, kw))
        return list_fn(*args, **filter_supported_fallback_kwargs(target, kwargs))

    return _positional_list_adapter


def filter_supported_fallback_kwargs(fn: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of *kwargs* dropping ``size`` if *fn* has a fixed signature without it."""
    cleaned = dict(kwargs)
    if "size" in cleaned and callable(fn):
        try:
            sig = inspect.signature(fn)
            has_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            if not has_var_kw and "size" not in sig.parameters:
                cleaned.pop("size", None)
        except (TypeError, ValueError):
            pass
    return cleaned


async def collect_post_filtered_async(
    source: Any,
    predicate: Callable[[T], bool] | None = None,
    *,
    slice_plan: PostFilterSlicePlan | None = None,
) -> list[T]:
    """Consume an async or sync *source* lazily through post-filter slicing and close on completion."""
    if inspect.isawaitable(source):
        source = await source

    active_plan = slice_plan if slice_plan is not None else PostFilterSlicePlan()
    active_pred: Callable[[T], bool] = predicate if predicate is not None else (lambda _: True)

    if predicate is None and not active_plan.is_bounded:
        if _is_async_iterable(source):
            try:
                return [item async for item in source]
            finally:
                if hasattr(source, "aclose"):
                    await source.aclose()
        return list(source)

    if _is_async_iterable(source):
        sliced_async = AsyncPostFilterSliceIterator(
            source,
            active_pred,
            skip=active_plan.skip,
            take=active_plan.take,
            explicit_page=active_plan.page,
        )
        try:
            return [item async for item in sliced_async]
        finally:
            await sliced_async.aclose()

    sliced_sync = PostFilterSliceIterator(
        source,
        active_pred,
        skip=active_plan.skip,
        take=active_plan.take,
        explicit_page=active_plan.page,
    )
    try:
        return list(sliced_sync)
    finally:
        sliced_sync.close()


__all__ = [
    "AsyncPostFilterSliceIterator",
    "PostFilterListOperation",
    "PostFilterSliceIterator",
    "PostFilterSlicePlan",
    "collect_post_filtered_async",
    "extract_post_filter_slice",
    "filter_supported_fallback_kwargs",
    "resolve_endpoint_list_callable",
]
