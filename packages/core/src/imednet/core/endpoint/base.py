"""Base endpoint mix-in for all API resource endpoints."""

from __future__ import annotations

import builtins
from collections.abc import Callable, Iterable, Mapping
from typing import Any, TypeVar

from imednet.constants import DEFAULT_PAGE_SIZE, LARGE_PAGE_SIZE
from imednet.core.context import (
    is_strict_mode,
    reset_strict_mode_context,
    set_strict_mode_context,
    strict_mode_context,
)
from imednet.core.endpoint.abc import EndpointABC
from imednet.core.endpoint.dispatch import (
    AsyncEndpointContext,
    SyncEndpointContext,
    execute_get,
    execute_list,
    execute_operation,
)
from imednet.core.endpoint.operations import FilterGetOperation, ListOperation
from imednet.core.endpoint.operations.get import PathGetOperation
from imednet.core.endpoint.strategies import (
    COMMON_LIST_PARAM_MAPPING,
    DefaultParamProcessor,
    OptionalStudyKeyStrategy,
    PopStudyKeyStrategy,
    StudyKeyStrategy,
)
from imednet.core.endpoint.structs import ListRequestState, ParamState
from imednet.core.paginator import AsyncPaginator, Paginator
from imednet.core.parsing import get_model_parser
from imednet.core.protocols import AsyncRequesterProtocol, ParamProcessor, RequesterProtocol
from imednet.errors.validation import ConfigurationError
from imednet.models.base import ImednetBaseModel
from imednet.utils.filters import (
    _camel_to_snake,
    _snake_to_camel,
    build_filter_string,
    compile_raw_filter_expression,
    compile_sort_parameter,
    derive_model_sort_attributes,
    extract_filter_attributes,
    normalize_filter_connectors,
    validate_filter_key,
    validate_filter_syntax,
    validate_record_filter,
)
from imednet.utils.typing import FilterValue, ItemId
from imednet.utils.url import build_safe_path, validate_path_segment

T = TypeVar("T", bound=ImednetBaseModel)


class GenericEndpoint(EndpointABC[T]):
    """Generic base for endpoint wrappers.

    Handles context injection and basic path building.
    Does NOT include EDC-specific logic.
    """

    BASE_PATH = ""
    _client: RequesterProtocol | None
    _async_client: AsyncRequesterProtocol | None
    _strict_mode: bool | None = None

    def __init__(
        self,
        client: RequesterProtocol | None = None,
        async_client: AsyncRequesterProtocol | None = None,
    ) -> None:
        """Initialize the generic endpoint.

        Args:
            client: Synchronous requester instance.
            async_client: Asynchronous requester instance.
        """
        self._client = client
        self._async_client = async_client
        self._strict_mode = None

    def _auto_filter(self, filters: dict[str, Any]) -> dict[str, Any]:
        """Pass-through for filters in generic endpoints."""
        return filters

    def _build_path(self, *segments: Any) -> str:
        """Return an API path joining static :data:`BASE_PATH` with validated segments.

        Args:
            *segments: URL path segments to append.

        Returns:
            The full API path string.
        """
        static_base = build_safe_path(self.BASE_PATH) if self.BASE_PATH else ""
        dynamic_tail = build_safe_path("", *segments) if segments else ""
        parts = [part for part in (static_base, dynamic_tail) if part]
        return "/" + "/".join(parts)

    def _require_sync_client(self) -> RequesterProtocol:
        """Return the configured sync client or raise if missing."""
        if self._client is None:
            raise RuntimeError("Sync client not configured")
        return self._client

    def _require_async_client(self) -> AsyncRequesterProtocol:
        """Return the configured async client or raise if missing."""
        if self._async_client is None:
            raise RuntimeError("Async client not configured")
        return self._async_client

    def _effective_strict_mode(self) -> bool | None:
        """Return the strict validation mode configured on this endpoint or its client."""
        if isinstance(self._strict_mode, bool):
            return self._strict_mode
        requester = self._client if self._client is not None else self._async_client
        client_strict = getattr(requester, "strict_mode", None)
        return client_strict if isinstance(client_strict, bool) else None

    def _parse_item(self, item: Any) -> T:
        """Parse a raw API item into a Pydantic model instance."""
        parse_func = get_model_parser(self.MODEL)
        strict_mode = self._effective_strict_mode()
        if strict_mode is None or is_strict_mode() is strict_mode:
            return parse_func(item)
        token = set_strict_mode_context(strict_mode)
        try:
            return parse_func(item)
        finally:
            reset_strict_mode_context(token)

    def _resolve_parse_func(self) -> Callable[[Any], T]:
        """Return the function used to parse items for this endpoint."""
        parse_func = get_model_parser(self.MODEL)
        strict_mode = self._effective_strict_mode()
        if strict_mode is None:
            return parse_func

        def _parse_with_strict_mode(item: Any) -> T:
            if is_strict_mode() is strict_mode:
                return parse_func(item)
            token = set_strict_mode_context(strict_mode)
            try:
                return parse_func(item)
            finally:
                reset_strict_mode_context(token)

        return _parse_with_strict_mode

    @staticmethod
    def _require_item_id(item_id: ItemId) -> None:
        """Ensure that an item ID was provided."""
        if item_id is None:
            raise TypeError("Missing required argument: item_id")


class _GetEndpointBase(GenericEndpoint[T]):
    """Generic base for endpoints providing single-resource retrieval."""

    @execute_operation
    def get(self, study_key: str | None, item_id: ItemId) -> PathGetOperation[T]:
        """Retrieve a single resource by its ID.

        Args:
            study_key: The study key.
            item_id: The ID of the resource to retrieve.

        Returns:
            The requested resource.
        """
        self._require_item_id(item_id)
        self._validate_study_key(study_key)
        validate_path_segment(item_id, name="item_id")
        path = self._get_endpoint_path(study_key, item_id)
        return PathGetOperation[T](
            path=path,
            parse_func=self._resolve_parse_func(),
            not_found_func=lambda: self._raise_not_found(study_key, item_id),
        )


class _ListEndpointBase(GenericEndpoint[T]):
    """Generic base for endpoints that provide list functionality without single-resource retrieval.

    Uses composable operations to provide standard list operations.
    """

    PAGE_SIZE: int = DEFAULT_PAGE_SIZE
    PAGINATOR_CLS: type[Paginator] = Paginator
    ASYNC_PAGINATOR_CLS: type[AsyncPaginator] = AsyncPaginator
    PARAM_PROCESSOR: ParamProcessor | None = None
    PARAM_PROCESSOR_CLS: type[ParamProcessor] = DefaultParamProcessor
    STUDY_KEY_STRATEGY: StudyKeyStrategy | None = None
    FILTER_ATTRIBUTES: frozenset[str] | None = None
    LOCAL_FILTER_ATTRIBUTES: frozenset[str] | None = None
    SORT_ATTRIBUTES: frozenset[str] | None = None
    SUPPORTED_QUERY_PARAMS: frozenset[str] | None = None
    ALLOW_RECORD_DATA_SORT: bool = False

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        model_cls = getattr(cls, "MODEL", None)
        if cls.SORT_ATTRIBUTES is None and isinstance(model_cls, type):
            cls.SORT_ATTRIBUTES = derive_model_sort_attributes(
                model_cls,
                local_attributes=cls.LOCAL_FILTER_ATTRIBUTES,
            )
        if cls.SUPPORTED_QUERY_PARAMS is None and isinstance(model_cls, type):
            supported = set(COMMON_LIST_PARAM_MAPPING.values())
            mapping = getattr(cls.PARAM_PROCESSOR, "mapping", None)
            if isinstance(mapping, Mapping):
                supported.update(mapping.values())
            cls.SUPPORTED_QUERY_PARAMS = frozenset(supported)

    @property
    def study_key_strategy(self) -> StudyKeyStrategy:
        """Return the strategy for handling study keys in this endpoint."""
        if self.STUDY_KEY_STRATEGY:
            return self.STUDY_KEY_STRATEGY
        if self.requires_study_key:
            return PopStudyKeyStrategy()
        return OptionalStudyKeyStrategy()

    @property
    def param_processor(self) -> ParamProcessor:
        """Return the parameter processor for this endpoint."""
        if self.PARAM_PROCESSOR:
            return self.PARAM_PROCESSOR
        return self.PARAM_PROCESSOR_CLS()

    def _get_supported_query_params(self) -> frozenset[str]:
        """Return the canonical top-level query parameters supported by this endpoint."""
        if self.SUPPORTED_QUERY_PARAMS is not None:
            return self.SUPPORTED_QUERY_PARAMS
        supported = set(COMMON_LIST_PARAM_MAPPING.values())
        mapping = getattr(self.param_processor, "mapping", None)
        if isinstance(mapping, Mapping):
            supported.update(mapping.values())
        return frozenset(supported)

    def _validate_filter_attributes(
        self,
        raw_keys: Iterable[str],
        *,
        normalize_snake: bool,
    ) -> None:
        """Validate filter keys against the endpoint's documented allowlist."""
        invalid: list[str] = []
        for key in raw_keys:
            if normalize_snake:
                validate_filter_key(key)
                attr = _snake_to_camel(key)
            else:
                attr = key
            if self.FILTER_ATTRIBUTES is not None and attr not in self.FILTER_ATTRIBUTES:
                label = f"{key} ({attr})" if normalize_snake and key != attr else attr
                invalid.append(label)

        if invalid:
            invalid_str = ", ".join(dict.fromkeys(invalid))
            allowed_str = (
                ", ".join(sorted(self.FILTER_ATTRIBUTES)) if self.FILTER_ATTRIBUTES else "none"
            )
            raise ConfigurationError(
                f"Unsupported filter attribute(s) for {self.__class__.__name__}: "
                f"{invalid_str}. Allowed filter attributes: {allowed_str}."
            )

    def _resolve_params(
        self,
        study_key: str | None,
        extra_params: dict[str, Any] | None,
        filters: dict[str, Any],
    ) -> ParamState:
        """Resolve filters and extra parameters into a ParamState.

        Args:
            study_key: The study key to use.
            extra_params: Additional query parameters.
            filters: Key-value filters to apply.

        Returns:
            A ParamState containing the resolved study, parameters, and other filters.
        """
        explicit_study_key_filter = study_key is not None and "studyKey" in filters
        filters = self._auto_filter(filters.copy())
        supported_query_params = self._get_supported_query_params()

        resolved_extra: dict[str, Any] = extra_params.copy() if extra_params is not None else {}
        if "recordDataFilter" in supported_query_params and "record_data_filter" in resolved_extra:
            rdf_alias_val = resolved_extra.pop("record_data_filter")
            if rdf_alias_val is not None:
                if (
                    "recordDataFilter" in resolved_extra
                    and resolved_extra["recordDataFilter"] is not None
                    and resolved_extra["recordDataFilter"] != rdf_alias_val
                ):
                    raise ConfigurationError(
                        "Conflicting values provided for query parameter 'recordDataFilter'."
                    )
                resolved_extra["recordDataFilter"] = rdf_alias_val

        processed_filters, special_params = self.param_processor.process_filters(filters)
        if special_params:
            for key, val in special_params.items():
                if (
                    key in resolved_extra
                    and resolved_extra[key] is not None
                    and resolved_extra[key] != val
                ):
                    raise ConfigurationError(
                        f"Conflicting values provided for query parameter '{key}'."
                    )
                resolved_extra[key] = val

        if resolved_extra:
            unsupported_query = sorted(k for k in resolved_extra if k not in supported_query_params)
            if unsupported_query:
                allowed_query = ", ".join(sorted(supported_query_params))
                raise ConfigurationError(
                    f"Unsupported query parameter(s) for {self.__class__.__name__}: "
                    f"{', '.join(unsupported_query)}. "
                    f"Allowed query parameters: {allowed_query}."
                )

        extra_params = resolved_extra or None

        if study_key is not None:
            if not self.requires_study_key and "studyKey" in processed_filters:
                processed_filters["study_key"] = study_key
            else:
                processed_filters["studyKey"] = study_key

        study, processed_filters = self.study_key_strategy.process(processed_filters)
        self._validate_study_key(study)

        keys_to_validate = list(processed_filters.keys())
        if explicit_study_key_filter and "studyKey" not in keys_to_validate:
            keys_to_validate.append("studyKey")
        self._validate_filter_attributes(keys_to_validate, normalize_snake=True)

        other_filters = {k: v for k, v in processed_filters.items() if k != "studyKey"}

        raw_model = getattr(self, "MODEL", None)
        model_cls = raw_model if isinstance(raw_model, type) else None
        raw_filter = extra_params.get("filter") if extra_params else None
        compiled_raw_filter: str | None = None
        if raw_filter is not None:
            is_blank_or_none = isinstance(raw_filter, str) and (
                not raw_filter.strip() or raw_filter.strip().lower() == "none"
            )
            if not is_blank_or_none:
                if self.FILTER_ATTRIBUTES is not None and not self.FILTER_ATTRIBUTES:
                    validate_filter_syntax(raw_filter)
                    extracted = extract_filter_attributes(raw_filter)
                    if extracted:
                        self._validate_filter_attributes(extracted, normalize_snake=False)
                    raise ConfigurationError(
                        f"Unsupported filter attribute(s) for {self.__class__.__name__}: "
                        "filter. Allowed filter attributes: none."
                    )
                validate_filter_syntax(raw_filter)
                self._validate_filter_attributes(
                    extract_filter_attributes(raw_filter),
                    normalize_snake=False,
                )
                compiled_raw_filter = compile_raw_filter_expression(
                    raw_filter,
                    model=model_cls,
                )

        params: dict[str, Any] = {}
        if extra_params:
            params.update(extra_params)
        params.pop("filter", None)

        always_empty = any(
            isinstance(value, list) and len(value) == 0 for value in processed_filters.values()
        )
        non_empty_filters = (
            {
                key: value
                for key, value in processed_filters.items()
                if not (isinstance(value, list) and len(value) == 0)
            }
            if always_empty
            else processed_filters
        )

        if non_empty_filters:
            built_filter = build_filter_string(non_empty_filters, model=model_cls)
            if compiled_raw_filter:
                combined_filter = f"{compiled_raw_filter};{built_filter}"
                validate_filter_syntax(combined_filter)
                params["filter"] = combined_filter
            elif built_filter:
                params["filter"] = built_filter
        elif compiled_raw_filter:
            params["filter"] = compiled_raw_filter

        if "size" in params and params["size"] is not None:
            from imednet.core.paginator import _parse_int_param

            raw_size = _parse_int_param("size", params["size"])
            if raw_size <= 0:
                raise ValueError(f"size must be a positive integer, got {raw_size}")
            params["size"] = min(raw_size, LARGE_PAGE_SIZE)

        if "sort" in params and params["sort"] is not None:
            params["sort"] = compile_sort_parameter(
                params["sort"],
                sort_attributes=self.SORT_ATTRIBUTES,
                model=model_cls,
                allow_record_data=self.ALLOW_RECORD_DATA_SORT,
                endpoint_name=self.__class__.__name__,
            )

        if "recordDataFilter" in supported_query_params:
            record_data_filter = params.get("recordDataFilter")
            if record_data_filter is not None:
                validate_record_filter(record_data_filter)
                if isinstance(record_data_filter, str):
                    stripped_rdf = record_data_filter.strip()
                    if stripped_rdf.lower() == "none":
                        normalized_rdf = stripped_rdf
                    elif stripped_rdf:
                        normalized_rdf = normalize_filter_connectors(stripped_rdf)
                    else:
                        normalized_rdf = record_data_filter
                    params["recordDataFilter"] = normalized_rdf

        return ParamState(
            study=study,
            params=params,
            other_filters=other_filters,
            always_empty=always_empty,
        )

    def _prepare_list_request(
        self,
        study_key: str | None,
        extra_params: dict[str, Any] | None,
        filters: dict[str, Any],
    ) -> ListRequestState[T]:
        """Prepare the state required for a list request.

        Args:
            study_key: Optional study key override.
            extra_params: Additional query parameters.
            filters: Resource filters.

        Returns:
            A ListRequestState containing path and resolved parameters.
        """
        param_state = self._resolve_params(study_key, extra_params, filters)
        study = param_state.study
        params = param_state.params

        path = self._get_endpoint_path(study)
        return ListRequestState(
            path=path,
            params=params,
            study=study,
            always_empty=param_state.always_empty,
        )

    @execute_list  # type: ignore
    def list(self, study_key: str | None = None, **filters: FilterValue) -> ListOperation[T]:
        """List resources matching the given filters.

        Args:
            study_key: Optional study key to override the default.
            **filters: Resource filters.

        Returns:
            An iterator over the matching resources.
        """
        _filters: dict[str, Any] = dict(filters)
        state = self._prepare_list_request(study_key, None, _filters)
        from imednet.core.endpoint.operations.list import ListOperation

        return ListOperation[T](
            path=state.path,
            params=state.params,
            page_size=self.PAGE_SIZE,
            parse_func=self._resolve_parse_func(),
            always_empty=state.always_empty,
        )

    def _list_sync(self, *a: Any, **k: Any) -> builtins.list[T]:
        from imednet.core.endpoint.operations.list import ListOperation

        study_key = k.pop("study_key", None)
        state = self._prepare_list_request(study_key, None, k)
        op = ListOperation[T](
            path=state.path,
            params=state.params,
            page_size=self.PAGE_SIZE,
            parse_func=self._resolve_parse_func(),
            always_empty=state.always_empty,
        )
        strict_mode = self._effective_strict_mode()
        if strict_mode is not None:
            with strict_mode_context(strict_mode):
                return list(op.execute_sync(self._require_sync_client(), self.PAGINATOR_CLS))
        return list(op.execute_sync(self._require_sync_client(), self.PAGINATOR_CLS))

    async def _list_async(self, *a: Any, **k: Any) -> builtins.list[T]:
        from imednet.core.endpoint.operations.list import ListOperation

        study_key = k.pop("study_key", None)
        state = self._prepare_list_request(study_key, None, k)
        op = ListOperation[T](
            path=state.path,
            params=state.params,
            page_size=self.PAGE_SIZE,
            parse_func=self._resolve_parse_func(),
            always_empty=state.always_empty,
        )
        strict_mode = self._effective_strict_mode()
        if strict_mode is not None:
            with strict_mode_context(strict_mode):
                return [
                    item
                    async for item in op.execute_async(
                        self._require_async_client(), self.ASYNC_PAGINATOR_CLS
                    )
                ]
        return [
            item
            async for item in op.execute_async(
                self._require_async_client(), self.ASYNC_PAGINATOR_CLS
            )
        ]


class _ListGetEndpointBase(_ListEndpointBase[T]):
    """Generic base for endpoints that provide list and get-by-filter functionality.

    Uses composable operations to provide standard list/get read operations.
    """

    _lookup_key_hint: str | None = None

    def _validate_item_id(self, item_id: object) -> int:
        """Validate a single-item identifier before constructing the lookup filter."""
        if isinstance(item_id, str):
            validate_path_segment(item_id, name="item_id")
        if isinstance(item_id, bool) or not isinstance(item_id, int) or item_id < 0:
            endpoint_label = (
                f"{self.PATH[:1].upper()}{self.PATH[1:]}" if self.PATH else type(self).__name__
            )
            hint_key = self._lookup_key_hint or self._id_param
            raise ValueError(
                f"{endpoint_label} endpoint get() requires a non-negative integer "
                f"{self._id_param}, got {item_id!r}. "
                f"To look up {self.PATH or 'items'} by {hint_key}, "
                f"use list(study_key, {hint_key}=...)."
            )
        return item_id

    def _validate_get_result(self, items: list[T], study_key: str | None, item_id: ItemId) -> T:
        """Validate that a get operation returned exactly one item.

        Args:
            items: The list of items returned by the filter.
            study_key: The study key used for the request.
            item_id: The ID of the item being requested.

        Returns:
            The first item in the list.

        Raises:
            NotFoundError: If the list is empty.
        """
        if not items:
            self._raise_not_found(study_key, item_id)
        return items[0]

    def _matches_item_id(self, item: T, attr_name: str, item_id: ItemId) -> bool:
        """Return True when ``item`` matches ``item_id`` by snake_case or API attribute name."""
        return bool(getattr(item, attr_name, getattr(item, self._id_param, None)) == item_id)

    def _build_unfiltered_list_operation(
        self, study_key: str | None, filters: dict[str, Any]
    ) -> ListOperation[T]:
        """Construct a ListOperation for streaming unfiltered lookups."""
        state = self._prepare_list_request(study_key, None, filters)
        return ListOperation[T](
            path=state.path,
            params=state.params,
            page_size=self.PAGE_SIZE,
            parse_func=self._resolve_parse_func(),
            always_empty=state.always_empty,
        )

    def _stream_find_sync(
        self,
        client: RequesterProtocol,
        paginator_cls: type[Paginator],
        *,
        target_id: ItemId,
        attr_name: str,
        study_key: str | None = None,
        **filters: Any,
    ) -> builtins.list[T]:
        """Stream items synchronously and stop as soon as ``target_id`` is found."""
        op = self._build_unfiltered_list_operation(study_key, filters)
        iterator = op.execute_sync(client, paginator_cls)
        try:
            for item in iterator:
                if self._matches_item_id(item, attr_name, target_id):
                    return [item]
            return []
        finally:
            close_fn = getattr(iterator, "close", None)
            if callable(close_fn):
                close_fn()

    async def _stream_find_async(
        self,
        client: AsyncRequesterProtocol,
        paginator_cls: type[AsyncPaginator],
        *,
        target_id: ItemId,
        attr_name: str,
        study_key: str | None = None,
        **filters: Any,
    ) -> builtins.list[T]:
        """Stream items asynchronously and stop as soon as ``target_id`` is found."""
        op = self._build_unfiltered_list_operation(study_key, filters)
        iterator = op.execute_async(client, paginator_cls)
        try:
            async for item in iterator:
                if self._matches_item_id(item, attr_name, target_id):
                    return [item]
            return []
        finally:
            aclose_fn = getattr(iterator, "aclose", None)
            if callable(aclose_fn):
                await aclose_fn()

    @execute_get
    def get(self, study_key: str | None, item_id: int) -> FilterGetOperation[T]:
        """Retrieve a single resource by its ID.

        Args:
            study_key: The study key.
            item_id: The ID of the resource to retrieve.

        Returns:
            The requested resource.
        """
        self._require_item_id(item_id)
        if study_key is not None:
            self._validate_study_key(study_key)
        validated_id = self._validate_item_id(item_id)

        from imednet.core.endpoint.operations.filter_get import FilterGetOperation

        if self.FILTER_ATTRIBUTES is not None and self._id_param not in self.FILTER_ATTRIBUTES:
            attr_name = _camel_to_snake(self._id_param)

            def _find_sync(
                client: RequesterProtocol,
                paginator_cls: type[Paginator],
                *,
                study_key: str | None = None,
                **filters: Any,
            ) -> builtins.list[T]:
                return self._stream_find_sync(
                    client,
                    paginator_cls,
                    target_id=validated_id,
                    attr_name=attr_name,
                    study_key=study_key,
                    **filters,
                )

            async def _find_async(
                client: AsyncRequesterProtocol,
                paginator_cls: type[AsyncPaginator],
                *,
                study_key: str | None = None,
                **filters: Any,
            ) -> builtins.list[T]:
                return await self._stream_find_async(
                    client,
                    paginator_cls,
                    target_id=validated_id,
                    attr_name=attr_name,
                    study_key=study_key,
                    **filters,
                )

            return FilterGetOperation[T](
                study_key=study_key,
                item_id=validated_id,
                filters={},
                validate_func=self._validate_get_result,
                list_sync_func=_find_sync,
                list_async_func=_find_async,
            )

        filters: dict[str, Any] = {self._id_param: validated_id, "limit": 1}
        return FilterGetOperation[T](
            study_key=study_key,
            item_id=validated_id,
            filters=filters,
            validate_func=self._validate_get_result,
            list_sync_func=self._list_sync,
            list_async_func=self._list_async,
        )


class SyncListEndpoint(_ListEndpointBase[T], SyncEndpointContext):
    """Synchronous endpoint providing list-only functionality."""

    def __init__(
        self,
        client: RequesterProtocol,
    ) -> None:
        """Initialize the synchronous endpoint."""
        super().__init__(client=client)


class AsyncListEndpoint(_ListEndpointBase[T], AsyncEndpointContext):
    """Asynchronous endpoint providing list-only functionality."""

    def __init__(
        self,
        async_client: AsyncRequesterProtocol,
    ) -> None:
        """Initialize the asynchronous endpoint."""
        super().__init__(async_client=async_client)


class SyncGetEndpoint(_GetEndpointBase[T], SyncEndpointContext):
    """Synchronous endpoint providing single-resource get functionality."""

    def __init__(
        self,
        client: RequesterProtocol,
    ) -> None:
        """Initialize the synchronous endpoint."""
        super().__init__(client=client)


class AsyncGetEndpoint(_GetEndpointBase[T], AsyncEndpointContext):
    """Asynchronous endpoint providing single-resource get functionality."""

    def __init__(
        self,
        async_client: AsyncRequesterProtocol,
    ) -> None:
        """Initialize the asynchronous endpoint."""
        super().__init__(async_client=async_client)


class SyncListGetEndpoint(_ListGetEndpointBase[T], SyncEndpointContext):
    """Synchronous endpoint providing list and get functionality."""

    def __init__(
        self,
        client: RequesterProtocol,
    ) -> None:
        """Initialize the synchronous endpoint."""
        super().__init__(client=client)


class AsyncListGetEndpoint(_ListGetEndpointBase[T], AsyncEndpointContext):
    """Asynchronous endpoint providing list and get functionality."""

    def __init__(
        self,
        async_client: AsyncRequesterProtocol,
    ) -> None:
        """Initialize the asynchronous endpoint."""
        super().__init__(async_client=async_client)


# Backward-compatible aliases. New code should use Sync* / Async* classes.
GenericListGetEndpoint = SyncListGetEndpoint
GenericGetEndpoint = SyncGetEndpoint
GenericListEndpoint = SyncListEndpoint
