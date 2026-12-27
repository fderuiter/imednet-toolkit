"""Endpoint for managing users in a study."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from imednet.core.context import resolve_study_key, sdk_governance_context
from imednet.core.endpoint.edc_mixin import EdcAsyncListEndpoint, EdcSyncListEndpoint
from imednet.core.endpoint.strategies import MappingParamProcessor
from imednet.core.endpoint.structs import ParamState
from imednet.errors.validation import ConfigurationError
from imednet.models.users import User
from imednet.utils.filters import compile_sort_parameter, derive_model_sort_attributes

if TYPE_CHECKING:
    import pandas as pd


class UsersOperationDef:
    """Definition for User operations."""

    PATH = "users"
    MODEL = User
    PARAM_PROCESSOR = MappingParamProcessor(
        {
            "includeInactive": "includeInactive",
            "include_inactive": "includeInactive",
        },
        defaults={"includeInactive": "false"},
        param_types={"includeInactive": bool},
    )
    SUPPORTED_QUERY_PARAMS: frozenset[str] = frozenset(
        {"includeInactive", "page", "size", "limit", "sort"}
    )
    FILTER_ATTRIBUTES: frozenset[str] = frozenset()
    SORT_ATTRIBUTES: frozenset[str] = derive_model_sort_attributes(User)

    def _resolve_params(
        self,
        study_key: str | None,
        extra_params: dict[str, Any] | None,
        filters: dict[str, Any],
    ) -> ParamState:
        """Resolve parameters for the users endpoint with strict validation.

        Args:
            study_key: The study key.
            extra_params: Additional query parameters.
            filters: Key-value filters to apply.

        Returns:
            A ParamState containing the resolved study and parameters.

        Raises:
            ConfigurationError: If any unsupported query filter parameters are passed.
        """
        explicit_study_key_filter = study_key is not None and "studyKey" in filters
        filters = self._auto_filter(filters.copy())  # type: ignore[attr-defined]
        explicit_include_inactive = "includeInactive" in filters or "include_inactive" in filters

        resolved_extra: dict[str, Any] = extra_params.copy() if extra_params is not None else {}
        if "includeInactive" in resolved_extra:
            processor = self.param_processor  # type: ignore[attr-defined]
            if isinstance(processor, MappingParamProcessor):
                resolved_extra["includeInactive"] = processor.validate_param(
                    "includeInactive",
                    resolved_extra["includeInactive"],
                )

        processed_filters, special_params = self.param_processor.process_filters(filters)  # type: ignore[attr-defined]
        if special_params:
            for key, val in special_params.items():
                if key == "includeInactive" and "includeInactive" in resolved_extra:
                    if not explicit_include_inactive:
                        continue
                    if resolved_extra["includeInactive"] != val:
                        raise ConfigurationError(
                            "Conflicting values provided for query parameter 'includeInactive'."
                        )
                resolved_extra[key] = val

        if study_key is not None:
            processed_filters["studyKey"] = study_key

        study, processed_filters = self.study_key_strategy.process(processed_filters)  # type: ignore[attr-defined]
        self._validate_study_key(study)  # type: ignore[attr-defined]

        # Check for unsupported query parameters
        unsupported = [k for k in processed_filters if k != "studyKey"]
        if explicit_study_key_filter:
            unsupported.append("studyKey")
        if resolved_extra:
            unsupported.extend([k for k in resolved_extra if k not in self.SUPPORTED_QUERY_PARAMS])
        if unsupported:
            raise ConfigurationError(
                f"Endpoint '{self.__class__.__name__}' does not support query filtering. "
                f"Unsupported parameter(s): {', '.join(sorted(set(unsupported)))}."
            )

        params: dict[str, Any] = dict(resolved_extra)

        if "size" in params and params["size"] is not None:
            from imednet.constants import LARGE_PAGE_SIZE
            from imednet.core.paginator import _parse_int_param

            raw_size = _parse_int_param("size", params["size"])
            if raw_size <= 0:
                raise ValueError(f"size must be a positive integer, got {raw_size}")
            params["size"] = min(raw_size, LARGE_PAGE_SIZE)

        if "sort" in params and params["sort"] is not None:
            params["sort"] = compile_sort_parameter(
                params["sort"],
                sort_attributes=self.SORT_ATTRIBUTES,
                model=self.MODEL,
                endpoint_name=self.__class__.__name__,
            )

        # Ensure 'filter' is never generated under any circumstances
        params.pop("filter", None)

        return ParamState(study=study, params=params, other_filters={})


class UsersEndpoint(UsersOperationDef, EdcSyncListEndpoint[User]):  # type: ignore[misc]
    """Synchronous endpoint for managing Users."""

    def to_dataframe(
        self,
        study_key: str | None = None,
        *,
        mask_phi: bool = True,
        **filters: Any,
    ) -> pd.DataFrame:
        """Export queried users directly to a pandas DataFrame.

        Args:
            study_key: Optional study key override.
            mask_phi: Whether to mask sensitive PHI fields by default.
            **filters: Resource filters passed to :meth:`list`.

        Returns:
            A pandas DataFrame containing the queried users.

        Raises:
            ImportError: If pandas is not installed.
        """
        from imednet.utils.pandas import check_pandas, users_to_dataframe

        check_pandas("users_to_dataframe")
        with sdk_governance_context(self):
            resolved_study_key = resolve_study_key(
                study_key if study_key is not None else filters.get("studyKey"),
                requires_study_key=self.requires_study_key,
                allow_missing=True,
                validate=False,
                default_study_key=getattr(self, "_default_study_key", None),
                profile=getattr(self, "_profile", None),
            )
            users = list(self.list(study_key=study_key, **filters))
            return users_to_dataframe(users, mask_phi=mask_phi, study_key=resolved_study_key)


class AsyncUsersEndpoint(UsersOperationDef, EdcAsyncListEndpoint[User]):  # type: ignore[misc]
    """Asynchronous endpoint for managing Users."""

    async def to_dataframe(
        self,
        study_key: str | None = None,
        *,
        mask_phi: bool = True,
        **filters: Any,
    ) -> pd.DataFrame:
        """Export queried users asynchronously directly to a pandas DataFrame.

        Args:
            study_key: Optional study key override.
            mask_phi: Whether to mask sensitive PHI fields by default.
            **filters: Resource filters passed to :meth:`list`.

        Returns:
            A pandas DataFrame containing the queried users.

        Raises:
            ImportError: If pandas is not installed.
        """
        from imednet.utils.pandas import check_pandas, users_to_dataframe

        check_pandas("users_to_dataframe")
        with sdk_governance_context(self):
            resolved_study_key = resolve_study_key(
                study_key if study_key is not None else filters.get("studyKey"),
                requires_study_key=self.requires_study_key,
                allow_missing=True,
                validate=False,
                default_study_key=getattr(self, "_default_study_key", None),
                profile=getattr(self, "_profile", None),
            )
            users = [user async for user in self.list(study_key=study_key, **filters)]
            return users_to_dataframe(users, mask_phi=mask_phi, study_key=resolved_study_key)
