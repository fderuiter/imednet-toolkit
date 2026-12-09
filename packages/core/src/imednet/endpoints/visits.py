"""Endpoint for managing visits (interval instances) in a study."""

from imednet.constants import LARGE_PAGE_SIZE
from imednet.core.endpoint.edc_mixin import EdcAsyncListEndpoint, EdcSyncListEndpoint
from imednet.models.visits import Visit


class VisitsOperationDef:
    """Definition for Visit operations."""

    PATH = "visits"
    MODEL = Visit
    PAGE_SIZE = LARGE_PAGE_SIZE
    FILTER_ATTRIBUTES = frozenset(
        {
            "visitId",
            "intervalId",
            "intervalName",
            "subjectId",
            "subjectKey",
            "startDate",
            "endDate",
            "dueDate",
            "visitDate",
            "visitDateForm",
            "visitDateQuestion",
            "deleted",
            "dateCreated",
            "dateModified",
            "lastUpdated",
        }
    )


class VisitsEndpoint(VisitsOperationDef, EdcSyncListEndpoint[Visit]):  # type: ignore[misc]
    """Synchronous endpoint for managing Visits."""


class AsyncVisitsEndpoint(VisitsOperationDef, EdcAsyncListEndpoint[Visit]):  # type: ignore[misc]
    """Asynchronous endpoint for managing Visits."""
