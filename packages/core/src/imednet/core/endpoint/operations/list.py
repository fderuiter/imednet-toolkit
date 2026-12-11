"""Operation for executing list requests.

This module encapsulates the logic for fetching and parsing a list of resources
from the API, handling pagination seamlessly.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any, Generic, TypeVar

from imednet.core.paginator import AsyncPaginator, Paginator, _parse_int_param
from imednet.core.protocols import AsyncRequesterProtocol, RequesterProtocol

T = TypeVar("T")


class _PaginatedIterator(Iterator[T]):
    """Synchronous iterator over parsed items exposing pagination truncation state."""

    def __init__(self, paginator: Any, parse_func: Callable[[Any], T]) -> None:
        self._paginator = paginator
        self._parse_func = parse_func
        self._iterator: Iterator[Any] | None = None

    @property
    def cursor(self) -> int | None:
        """Return the active iterator cursor, or ``None`` before start and after exhaustion."""
        if self._iterator is not None and hasattr(self._iterator, "cursor"):
            return self._iterator.cursor  # type: ignore[no-any-return]
        return getattr(self._paginator, "cursor", None)

    @property
    def has_more(self) -> bool:
        """Return True if more items remain in the active iterator or underlying paginator."""
        if self._iterator is not None and hasattr(self._iterator, "has_more"):
            return bool(self._iterator.has_more)
        return bool(getattr(self._paginator, "has_more", False))

    def __iter__(self) -> _PaginatedIterator[T]:
        return self

    def __next__(self) -> T:
        if self._iterator is None:
            self._iterator = iter(self._paginator)
        return self._parse_func(next(self._iterator))

    def close(self) -> None:
        """Close the underlying paginator iterator if started."""
        if self._iterator is not None and hasattr(self._iterator, "close"):
            self._iterator.close()


class _AsyncPaginatedIterator(AsyncIterator[T]):
    """Asynchronous iterator over parsed items exposing pagination truncation state."""

    def __init__(self, paginator: Any, parse_func: Callable[[Any], T]) -> None:
        self._paginator = paginator
        self._parse_func = parse_func
        self._iterator: AsyncIterator[Any] | None = None

    @property
    def cursor(self) -> int | None:
        """Return the active async iterator cursor, or ``None`` before start and after exhaustion."""
        if self._iterator is not None and hasattr(self._iterator, "cursor"):
            return self._iterator.cursor  # type: ignore[no-any-return]
        return getattr(self._paginator, "cursor", None)

    @property
    def has_more(self) -> bool:
        """Return True if more items remain in the active async iterator or underlying paginator."""
        if self._iterator is not None and hasattr(self._iterator, "has_more"):
            return bool(self._iterator.has_more)
        return bool(getattr(self._paginator, "has_more", False))

    def __aiter__(self) -> _AsyncPaginatedIterator[T]:
        return self

    async def __anext__(self) -> T:
        if self._iterator is None:
            self._iterator = self._paginator.__aiter__()
        item = await self._iterator.__anext__()
        return self._parse_func(item)

    async def aclose(self) -> None:
        """Close the underlying async paginator iterator if started."""
        if self._iterator is not None and hasattr(self._iterator, "aclose"):
            await self._iterator.aclose()


class _EmptyPaginatedIterator(Iterator[T]):
    """Exhausted synchronous iterator returned when a filter is unsatisfiable."""

    @property
    def cursor(self) -> int | None:
        """Return ``None`` because no pages are fetched or remaining."""
        return None

    @property
    def has_more(self) -> bool:
        """Return ``False`` because this iterator is already exhausted."""
        return False

    def __iter__(self) -> _EmptyPaginatedIterator[T]:
        return self

    def __next__(self) -> T:
        raise StopIteration

    def close(self) -> None:
        """No-op close for an already exhausted iterator."""


class _AsyncEmptyPaginatedIterator(AsyncIterator[T]):
    """Exhausted asynchronous iterator returned when a filter is unsatisfiable."""

    @property
    def cursor(self) -> int | None:
        """Return ``None`` because no pages are fetched or remaining."""
        return None

    @property
    def has_more(self) -> bool:
        """Return ``False`` because this async iterator is already exhausted."""
        return False

    def __aiter__(self) -> _AsyncEmptyPaginatedIterator[T]:
        return self

    async def __anext__(self) -> T:
        raise StopAsyncIteration

    async def aclose(self) -> None:
        """No-op async close for an already exhausted iterator."""


class ListOperation(Generic[T]):
    """Operation for executing list requests.

    Encapsulates the logic for setting up a paginator, iterating through pages,
    and parsing the results.
    """

    def __init__(
        self,
        path: str,
        params: dict[str, Any],
        page_size: int,
        parse_func: Callable[[Any], T],
        *,
        max_concurrency: int | None = None,
        always_empty: bool = False,
    ) -> None:
        """Initialize the list operation.

        Args:
            path: The API endpoint path.
            params: Query parameters for the request.
            page_size: The number of items per page.
            parse_func: A function to parse a raw JSON item into the model T.
            max_concurrency: Optional concurrency limit for async page prefetching (>= 1).
            always_empty: When ``True``, short-circuit execution to an exhausted empty iterator
                without issuing any HTTP requests.
        """
        self.path = path
        self.params = params
        self.page_size = page_size
        self.parse_func = parse_func
        self.always_empty = always_empty
        if max_concurrency is not None:
            parsed_concurrency = _parse_int_param("max_concurrency", max_concurrency)
            if parsed_concurrency < 1:
                raise ValueError(
                    f"Pagination 'max_concurrency' must be >= 1, got {parsed_concurrency}."
                )
            self.max_concurrency: int | None = parsed_concurrency
        else:
            self.max_concurrency = None

    def _process_item(self, item: Any) -> T:
        """Process a single raw item from the paginator."""
        return self.parse_func(item)

    def execute_sync(
        self,
        client: RequesterProtocol,
        paginator_cls: type[Paginator],
    ) -> Iterator[T]:
        """Execute synchronous list request.

        Args:
            client: The synchronous HTTP client.
            paginator_cls: The paginator class to use.

        Returns:
            An iterator of parsed items.
        """
        if self.always_empty:
            return _EmptyPaginatedIterator[T]()
        paginator = paginator_cls(
            client,
            self.path,
            params=self.params,
            page_size=self.page_size,
        )
        parse_func = (
            self.parse_func
            if type(self)._process_item is ListOperation._process_item
            else self._process_item
        )
        return _PaginatedIterator(paginator, parse_func)

    def execute_async(
        self,
        client: AsyncRequesterProtocol,
        paginator_cls: type[AsyncPaginator],
    ) -> AsyncIterator[T]:
        """Execute asynchronous list request.

        Args:
            client: The asynchronous HTTP client.
            paginator_cls: The async paginator class to use.

        Returns:
            An async iterator of parsed items.
        """
        if self.always_empty:
            return _AsyncEmptyPaginatedIterator[T]()
        paginator_kwargs: dict[str, Any] = {
            "params": self.params,
            "page_size": self.page_size,
        }
        if self.max_concurrency is not None:
            paginator_kwargs["max_concurrency"] = self.max_concurrency
        paginator = paginator_cls(
            client,
            self.path,
            **paginator_kwargs,
        )
        parse_func = (
            self.parse_func
            if type(self)._process_item is ListOperation._process_item
            else self._process_item
        )
        return _AsyncPaginatedIterator(paginator, parse_func)
