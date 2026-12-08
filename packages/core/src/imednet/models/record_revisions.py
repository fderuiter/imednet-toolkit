# pylint: disable=duplicate-code
"""Record revision history models for iMedNet."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from itertools import pairwise
from typing import Any, Self

from pydantic import (
    Field,
    ValidationError,
    ValidationInfo,
    ValidatorFunctionWrapHandler,
    field_validator,
    model_validator,
)

from imednet.models._lifecycle import coerce_field_status, is_entity_deleted
from imednet.models.base import ImednetBaseModel
from imednet.models.engine import ModelEngine
from imednet.models.records import RecordStatus, normalize_record_status
from imednet.spi.utils import parse_revision_timestamp_utc

_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)


def _parse_revision_timestamp(value: Any) -> datetime | None:
    """Parse an optional revision timestamp into a UTC-normalized datetime."""
    return parse_revision_timestamp_utc(value)


def _validate_revision_bounds(
    record_revision: int | None,
    data_revision: int | None,
) -> None:
    """Validate 21 CFR Part 11 numeric bounds on a record revision entry."""
    if isinstance(record_revision, bool):
        raise ValueError("record_revision must be an integer >= 1, not bool.")
    if isinstance(data_revision, bool):
        raise ValueError("data_revision must be an integer >= 0, not bool.")
    if record_revision is not None and record_revision < 1:
        raise ValueError(f"record_revision must be >= 1, got {record_revision}.")
    if data_revision is not None and data_revision < 0:
        raise ValueError(f"data_revision must be >= 0, got {data_revision}.")
    if (
        record_revision is not None
        and data_revision is not None
        and data_revision > record_revision
    ):
        raise ValueError(
            f"data_revision ({data_revision}) cannot exceed record_revision ({record_revision})."
        )


@ModelEngine.register
class RecordRevision(ImednetBaseModel):
    """Historical version of a record including change reason and user."""

    record_revision: int | None = Field(default=None, alias="recordRevision")
    data_revision: int | None = Field(default=None, alias="dataRevision")
    record_status: RecordStatus | str | None = Field(default=None, alias="recordStatus")

    @field_validator("record_revision", "data_revision", mode="before")
    @classmethod
    def _reject_bool_revisions(cls, value: Any, info: ValidationInfo) -> Any:
        """Reject boolean values before permissive integer coercion."""
        if isinstance(value, bool):
            raise ValueError(f"{info.field_name} must be an integer, not bool.")
        return value

    @model_validator(mode="after")
    def _validate_bounds(self) -> Self:  # noqa: N804
        """Enforce ``record_revision >= 1`` and ``0 <= data_revision <= record_revision``."""
        _validate_revision_bounds(self.record_revision, self.data_revision)
        return self

    @field_validator("record_status", mode="wrap")
    @classmethod
    def _validate_record_status(
        cls,
        value: Any,
        handler: ValidatorFunctionWrapHandler,
    ) -> RecordStatus | str | None:
        """Preserve verbatim record statuses unless matching an exact RecordStatus value."""
        return coerce_field_status(RecordStatus, value, handler)

    def __setattr__(self, name: str, value: Any) -> None:
        """Enforce revision bounds and status normalization on direct attribute mutation."""
        if name in {"record_revision", "data_revision"} and (
            "record_revision" in self.__dict__ or "data_revision" in self.__dict__
        ):
            next_rec_rev = value if name == "record_revision" else self.record_revision
            next_data_rev = value if name == "data_revision" else self.data_revision
            _validate_revision_bounds(next_rec_rev, next_data_rev)
        elif name == "record_status" and "record_status" in self.__dict__:
            value = normalize_record_status(value)
        super().__setattr__(name, value)

    def validate_follows(
        self,
        previous: RecordRevision,
        *,
        allow_partial: bool = False,
    ) -> bool:
        """Validate that this revision chronologically follows *previous*.

        Args:
            previous: Immediately preceding revision in the sequence.
            allow_partial: When True, allow gaps > +1 in ``record_revision`` for
                actor-filtered or date-bounded audit slices while still enforcing
                strictly increasing ``record_revision``, non-decreasing ``data_revision``,
                ordered ``date_created`` timestamps, and irreversible deletions.
        """
        if previous.record_revision is None or self.record_revision is None:
            raise ValueError("RecordRevision chain validation requires non-null record_revision.")
        if self.record_revision <= previous.record_revision:
            raise ValueError(
                f"Non-monotonic record_revision: {self.record_revision} must be greater than "
                f"previous {previous.record_revision}."
            )
        if previous.data_revision is not None and self.data_revision is not None:
            if self.data_revision < previous.data_revision:
                raise ValueError(
                    f"Decreasing data_revision: {self.data_revision} cannot be less than "
                    f"previous {previous.data_revision}."
                )
            record_delta = self.record_revision - previous.record_revision
            data_delta = self.data_revision - previous.data_revision
            if data_delta > record_delta:
                raise ValueError(
                    f"Invalid data_revision jump: {self.data_revision} - {previous.data_revision} "
                    f"({data_delta}) exceeds record_revision delta "
                    f"{self.record_revision} - {previous.record_revision} ({record_delta})."
                )
        prev_dt = _parse_revision_timestamp(getattr(previous, "date_created", None))
        curr_dt = _parse_revision_timestamp(getattr(self, "date_created", None))
        if prev_dt is not None and curr_dt is not None and curr_dt < prev_dt:
            raise ValueError(
                f"Backdated date_created: {getattr(self, 'date_created', None)!r} precedes "
                f"previous {getattr(previous, 'date_created', None)!r}."
            )
        prev_raw_deleted = getattr(previous, "deleted", None)
        curr_raw_deleted = getattr(self, "deleted", None)
        prev_status = normalize_record_status(getattr(previous, "record_status", None))
        curr_status = normalize_record_status(getattr(self, "record_status", None))
        if bool(prev_raw_deleted) and not is_entity_deleted(
            curr_raw_deleted, curr_status, RecordStatus.DELETED
        ):
            raise ValueError(
                "Irreversible deletion violated: deleted record cannot revert to active state."
            )
        if (
            prev_status == RecordStatus.DELETED
            and curr_status != RecordStatus.DELETED
            and not (curr_status is None and bool(curr_raw_deleted))
        ):
            raise ValueError(
                "Irreversible deletion violated: deleted record cannot revert to active state."
            )
        if not allow_partial and self.record_revision != previous.record_revision + 1:
            raise ValueError(
                f"Missing record_revision in chain: expected {previous.record_revision + 1}, "
                f"got {self.record_revision}."
            )
        return True

    def can_follow(
        self,
        previous: RecordRevision,
        *,
        allow_partial: bool = False,
    ) -> bool:
        """Return True if this revision monotonically follows *previous*."""
        try:
            return self.validate_follows(previous, allow_partial=allow_partial)
        except ValueError:
            return False

    @classmethod
    def validate_chain(
        cls,
        revisions: Sequence[RevisionInput],
        *,
        allow_partial: bool = False,
    ) -> list[RecordRevision]:
        """Validate a chronological sequence of record revisions for monotonicity."""
        return validate_record_revision_chain(revisions, allow_partial=allow_partial)


RevisionInput = RecordRevision | dict[str, Any]


def _coerce_revision_inputs(revisions: Sequence[RevisionInput]) -> list[RecordRevision]:
    """Coerce raw dicts or RecordRevision instances into a new list of RecordRevision models."""
    return [
        item if isinstance(item, RecordRevision) else RecordRevision.model_validate(item)
        for item in revisions
    ]


def _revision_chain_sort_key(
    idx: int,
    rev: RecordRevision,
) -> tuple[str, int, int, str, int, int, int, int, int, datetime, int, int, str, int]:
    """Build a total chronological sort key per (study, record) without mutating inputs."""
    study_scope = str(getattr(rev, "study_key", None) or "")
    rec_id = getattr(rev, "record_id", None)
    rec_oid = getattr(rev, "record_oid", None)
    if rec_id is not None:
        if isinstance(rec_id, int) and not isinstance(rec_id, bool):
            id_tier, id_int, id_str = 0, rec_id, ""
        else:
            id_tier, id_int, id_str = 1, 0, str(rec_id)
    elif rec_oid:
        id_tier, id_int, id_str = 2, 0, str(rec_oid)
    else:
        id_tier, id_int, id_str = 3, 0, ""

    rec_rev = rev.record_revision
    rev_null_rank, rev_num = (0, 0) if rec_rev is None else (1, int(rec_rev))

    data_rev = rev.data_revision
    data_null_rank, data_num = (1, 0) if data_rev is None else (0, int(data_rev))

    parsed_dt = _parse_revision_timestamp(getattr(rev, "date_created", None))
    dt_null_rank, dt_val = (1, _EPOCH_UTC) if parsed_dt is None else (0, parsed_dt)

    rev_id = getattr(rev, "record_revision_id", None)
    if rev_id is None:
        rev_id_null_rank, rev_id_int, rev_id_str = 2, 0, ""
    elif isinstance(rev_id, int) and not isinstance(rev_id, bool):
        rev_id_null_rank, rev_id_int, rev_id_str = 0, rev_id, ""
    else:
        rev_id_null_rank, rev_id_int, rev_id_str = 1, 0, str(rev_id)

    return (
        study_scope,
        id_tier,
        id_int,
        id_str,
        rev_null_rank,
        rev_num,
        data_null_rank,
        data_num,
        dt_null_rank,
        dt_val,
        rev_id_null_rank,
        rev_id_int,
        rev_id_str,
        idx,
    )


def sort_record_revision_chain(revisions: Sequence[RevisionInput]) -> list[RecordRevision]:
    """Return a new chronologically ordered list of RecordRevisions grouped by Record identity."""
    parsed = _coerce_revision_inputs(revisions)
    indexed = sorted(
        enumerate(parsed),
        key=lambda pair: _revision_chain_sort_key(pair[0], pair[1]),
    )
    return [rev for _, rev in indexed]


def validate_record_revision_chain(
    revisions: Sequence[RevisionInput],
    *,
    allow_partial: bool = False,
    allow_window_baseline: bool = False,
) -> list[RecordRevision]:
    """Validate strict or partial-slice 21 CFR Part 11 invariants across *revisions*."""
    parsed = _coerce_revision_inputs(revisions)
    chains: dict[tuple[str, str, Any], list[RecordRevision]] = {}
    for rev in parsed:
        study_scope = str(getattr(rev, "study_key", None) or "")
        rec_id = getattr(rev, "record_id", None)
        rec_oid = getattr(rev, "record_oid", None)
        if rec_id is not None:
            key: tuple[str, str, Any] = (study_scope, "id", rec_id)
        elif rec_oid:
            key = (study_scope, "oid", rec_oid)
        else:
            key = (study_scope, "unkeyed", None)
        chains.setdefault(key, []).append(rev)

    for group in chains.values():
        if not group:
            continue
        if group[0].record_revision is None:
            raise ValueError("RecordRevision chain validation requires non-null record_revision.")
        if not (allow_partial or allow_window_baseline) and group[0].record_revision != 1:
            raise ValueError(
                f"Missing initial record_revision in chain: expected 1, got {group[0].record_revision}."
            )
        for prev, curr in pairwise(group):
            curr.validate_follows(prev, allow_partial=allow_partial)

    return parsed


def is_valid_record_revision_chain(
    revisions: Sequence[RevisionInput],
    *,
    allow_partial: bool = False,
) -> bool:
    """Return True if *revisions* satisfy bounds and monotonic chain invariants."""
    try:
        validate_record_revision_chain(revisions, allow_partial=allow_partial)
        return True
    except (ValueError, ValidationError):
        return False


__all__ = [
    "RecordRevision",
    "RevisionInput",
    "is_valid_record_revision_chain",
    "sort_record_revision_chain",
    "validate_record_revision_chain",
]
