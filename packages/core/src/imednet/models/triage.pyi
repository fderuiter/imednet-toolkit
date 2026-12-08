"""Models for triage and reviewer workflows."""

from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import Field, field_validator

from imednet.models.base import ImednetBaseModel

class TriageStatus(str, Enum):
    """Enumeration of possible triage statuses."""

    NEW = "NEW"
    UNDER_REVIEW = "UNDER_REVIEW"
    RESOLVED = "RESOLVED"

    def can_transition_to(self, target: TriageStatus | str) -> bool: ...
    def validate_transition_to(self, target: TriageStatus | str) -> bool: ...
    @property
    def allowed_transitions(self) -> set[TriageStatus]: ...

ALLOWED_TRANSITIONS: dict[TriageStatus, set[TriageStatus]]

ALLOWED_STATUS_TRANSITIONS = ALLOWED_TRANSITIONS

def is_valid_transition(from_status: TriageStatus | str, to_status: TriageStatus | str) -> bool: ...
def validate_transition(from_status: TriageStatus | str, to_status: TriageStatus | str) -> bool: ...

validate_status_transition = validate_transition
is_valid_status_transition = is_valid_transition
can_transition = is_valid_transition

class TriageAnnotation(ImednetBaseModel):
    """Reviewer note attached to a triage item."""

    annotation_id: str = Field(..., min_length=1, alias="annotationId")
    user_id: str = Field(..., min_length=1, alias="userId")
    comment: str = Field(..., min_length=1)
    timestamp: datetime

    def __init__(
        self,
        *,
        annotation_id: str = ...,
        annotationId: str = ...,
        user_id: str = ...,
        userId: str = ...,
        comment: str,
        timestamp: datetime,
    ) -> None: ...

class TriageHistoryEntry(ImednetBaseModel):
    """Status transition audit entry for a triage item."""

    transition_id: str = Field(..., min_length=1, alias="transitionId")
    from_status: TriageStatus = Field(..., alias="fromStatus")
    to_status: TriageStatus = Field(..., alias="toStatus")
    user_id: str = Field(..., min_length=1, alias="userId")
    comment: str | None = None
    timestamp: datetime

    def __init__(
        self,
        *,
        transition_id: str = ...,
        transitionId: str = ...,
        from_status: TriageStatus = ...,
        fromStatus: TriageStatus = ...,
        to_status: TriageStatus = ...,
        toStatus: TriageStatus = ...,
        user_id: str = ...,
        userId: str = ...,
        comment: str | None = None,
        timestamp: datetime,
    ) -> None: ...
    @field_validator("comment", check_fields=False, mode="before")
    @classmethod
    def _normalise_comment(cls, value: object) -> object: ...

class TriageItem(ImednetBaseModel):
    """Core triage item used by queue and reviewer workflows."""

    item_id: str = Field(..., min_length=1, alias="itemId")
    study_key: str = Field(..., min_length=1, alias="studyKey")
    status: TriageStatus = TriageStatus.NEW
    assignee: str | None = None
    severity: str = Field(..., min_length=1)
    subject_key: str | None = Field(default=None, alias="subjectKey")
    record_id: int | None = Field(default=None, alias="recordId")
    variable: str | None = None
    query_type: str | None = Field(default=None, alias="queryType")
    description: str | None = None
    annotations: list[TriageAnnotation] = Field(default_factory=list[TriageAnnotation])
    history: list[TriageHistoryEntry] = Field(default_factory=list[TriageHistoryEntry])

    def __init__(
        self,
        *,
        item_id: str = ...,
        itemId: str = ...,
        study_key: str = ...,
        studyKey: str = ...,
        status: TriageStatus = TriageStatus.NEW,
        assignee: str | None = None,
        severity: str,
        subject_key: str | None = None,
        subjectKey: str | None = None,
        record_id: int | None = None,
        recordId: int | None = None,
        variable: str | None = None,
        query_type: str | None = None,
        queryType: str | None = None,
        description: str | None = None,
        annotations: list[TriageAnnotation] = ...,
        history: list[TriageHistoryEntry] = ...,
    ) -> None: ...
