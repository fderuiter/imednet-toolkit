"""CLI commands for managing queries."""

from __future__ import annotations

import argparse
from typing import Any

from imednet.models.queries import QueryStatus
from imednet.utils.filters import QUERY_STATUS_ATTRIBUTES

from ..utils import UniqueStoreAction, register_list_command

_QUERY_STATUS_CHOICES = tuple(s.value for s in QueryStatus)


def _parse_query_status(value: str) -> str:
    """Normalize a CLI ``--status`` token case-insensitively to ``QueryStatus``."""
    try:
        return QueryStatus(value).value
    except ValueError as exc:
        valid = ", ".join(_QUERY_STATUS_CHOICES)
        raise argparse.ArgumentTypeError(
            f"invalid status value: {value!r} (choose from {valid})"
        ) from exc


def _add_query_status_arg(list_parser: argparse.ArgumentParser) -> None:
    """Attach ``--status`` filter option to ``imednet queries list``."""
    list_parser.add_argument(
        "--status",
        dest="query_status",
        type=_parse_query_status,
        choices=_QUERY_STATUS_CHOICES,
        action=UniqueStoreAction,
        default=None,
        help="Filter queries locally by lifecycle status (OPEN, ANSWERED, CLOSED, CANCELLED).",
    )


def _extract_query_status_kwargs(args: argparse.Namespace) -> dict[str, Any]:
    """Build endpoint keyword arguments from ``--status``."""
    status_val = getattr(args, "query_status", None)
    if status_val is not None:
        return {"status": status_val}
    return {}


def setup_parser(subparsers: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Setup the parser for this module."""
    parser = subparsers.add_parser("queries", help="Manage queries.")
    register_list_command(
        parser,
        "queries",
        "queries",
        requires_study_key=True,
        summary_fields=[
            "annotation_id",
            "status",
            "subject_key",
            "variable",
            "annotation_type",
            "description",
            "date_created",
        ],
        multi_bound_attributes=QUERY_STATUS_ATTRIBUTES,
        extra_args_fn=_add_query_status_arg,
        extra_kwargs_fn=_extract_query_status_kwargs,
    )
