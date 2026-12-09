"""Unit tests for operation list."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from imednet.core.endpoint.operations.list import ListOperation


def test_list_operation_sync_uses_paginator():
    """Test that list operation sync uses paginator."""
    client = MagicMock()
    paginator_cls = MagicMock(return_value=[{"id": 1}, {"id": 2}])

    operation = ListOperation(
        path="/records", params={"q": "x"}, page_size=50, parse_func=lambda x: x
    )
    result = list(operation.execute_sync(client, paginator_cls))

    assert result == [{"id": 1}, {"id": 2}]
    paginator_cls.assert_called_once_with(client, "/records", params={"q": "x"}, page_size=50)


@pytest.mark.asyncio
async def test_list_operation_async_uses_paginator():
    """Test that list operation async uses paginator asynchronously."""

    class _AsyncPaginator:
        """Test suite for  AsyncPaginator."""

        def __init__(self, *_args, **_kwargs):
            """Initialize the test object."""

        async def __aiter__(self):
            """Helper function to   aiter  ."""
            for item in [{"id": 1}, {"id": 2}]:
                yield item

    paginator_cls = MagicMock(return_value=_AsyncPaginator())

    operation = ListOperation(path="/records", params={}, page_size=100, parse_func=lambda x: x)
    result = [item async for item in operation.execute_async(AsyncMock(), paginator_cls)]

    assert result == [{"id": 1}, {"id": 2}]


def test_list_operation_sync_passes_parse_func_directly_when_not_overridden():
    """ListOperation.execute_sync passes parse_func directly without _process_item wrapper."""
    client = MagicMock()
    paginator_cls = MagicMock(return_value=[{"id": 1}, {"id": 2}])

    def parse_item(raw):
        return raw["id"]

    operation = ListOperation(path="/records", params={}, page_size=50, parse_func=parse_item)
    iterator = operation.execute_sync(client, paginator_cls)

    assert iterator._parse_func is parse_item
    assert list(iterator) == [1, 2]


@pytest.mark.asyncio
async def test_list_operation_async_passes_parse_func_directly_when_not_overridden():
    """ListOperation.execute_async passes parse_func directly without _process_item wrapper."""

    class _AsyncPaginator:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aiter__(self):
            for item in [{"id": 1}, {"id": 2}]:
                yield item

    paginator_cls = MagicMock(return_value=_AsyncPaginator())

    def parse_item(raw):
        return raw["id"]

    operation = ListOperation(path="/records", params={}, page_size=50, parse_func=parse_item)
    iterator = operation.execute_async(AsyncMock(), paginator_cls)

    assert iterator._parse_func is parse_item
    assert [item async for item in iterator] == [1, 2]


def test_list_operation_subclass_overriding_process_item_sync():
    """Subclasses overriding _process_item continue to run their custom hook synchronously."""

    class _CustomListOperation(ListOperation[int]):
        def _process_item(self, item):
            return super()._process_item(item) * 10

    client = MagicMock()
    paginator_cls = MagicMock(return_value=[{"id": 1}, {"id": 2}])
    operation = _CustomListOperation(
        path="/records", params={}, page_size=50, parse_func=lambda raw: raw["id"]
    )
    iterator = operation.execute_sync(client, paginator_cls)

    assert iterator._parse_func == operation._process_item
    assert list(iterator) == [10, 20]


@pytest.mark.asyncio
async def test_list_operation_subclass_overriding_process_item_async():
    """Subclasses overriding _process_item continue to run their custom hook asynchronously."""

    class _CustomListOperation(ListOperation[int]):
        def _process_item(self, item):
            return super()._process_item(item) * 10

    class _AsyncPaginator:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aiter__(self):
            for item in [{"id": 1}, {"id": 2}]:
                yield item

    paginator_cls = MagicMock(return_value=_AsyncPaginator())
    operation = _CustomListOperation(
        path="/records", params={}, page_size=50, parse_func=lambda raw: raw["id"]
    )
    iterator = operation.execute_async(AsyncMock(), paginator_cls)

    assert iterator._parse_func == operation._process_item
    assert [item async for item in iterator] == [10, 20]
